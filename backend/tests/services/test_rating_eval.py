import re
from datetime import UTC, datetime

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from teky.db.models import Job
from teky.domain.enums import EntityType, RatingSource, RatingVerdict
from teky.llm.fake import FakeLLM, LLMCall, Reply
from teky.preferences import Preferences
from teky.services import scoring
from teky.services.events import record_event
from teky.services.ratings import band_of, concordance, rating_eval, save_rating
from teky.services.scoring import FitScore, score_fit
from tests.factories import make_job

YES, MAYBE, NO = RatingVerdict.YES, RatingVerdict.MAYBE, RatingVerdict.NO


def test_concordance_counts_pairs_the_score_orders_like_the_verdicts() -> None:
    assert concordance([(YES, 0.9), (MAYBE, 0.5), (NO, 0.2)]) == 1.0
    assert concordance([(YES, 0.2), (MAYBE, 0.5), (NO, 0.9)]) == 0.0
    assert concordance([(YES, 0.7), (MAYBE, 0.5), (NO, 0.9)]) == pytest.approx(1 / 3)
    assert concordance([(YES, 0.5), (NO, 0.5)]) == 0.5
    assert concordance([(YES, 0.9), (YES, 0.1)]) is None
    assert concordance([]) is None


def test_band_of_matches_the_next_to_rate_bands() -> None:
    assert band_of(0.6, 0.6) == "high"
    assert band_of(0.59, 0.6) == "middle"
    assert band_of(0.3, 0.6) == "middle"
    assert band_of(0.29, 0.6) == "low"
    assert band_of(0.0, 0.6) == "low"


async def _rate(db: AsyncSession, job_id, verdict: RatingVerdict, source=RatingSource.MANUAL):
    await save_rating(
        db, job_id, verdict=verdict, reason=None, source=source, now=datetime.now(UTC)
    )


@pytest.mark.db
async def test_rating_eval_leaves_out_unscored_provisional_and_prefilter_rejected(
    db: AsyncSession,
) -> None:
    kept = await make_job(db, "Backend Engineer", fit_score=0.9)
    zero = await make_job(db, "Sales Lead", fit_score=0.0)
    record_event(db, EntityType.JOB, zero.id, "fit_scored", {"score": 0.0, "reasons": ["Sales"]})
    unscored = await make_job(db, "Unscored")
    provisional = await make_job(db, "Provisional", fit_score=0.9)
    provisional.fit_provisional = True
    rejected = await make_job(db, "Prefilter Rejected", fit_score=0.0)
    record_event(db, EntityType.JOB, rejected.id, "fit_scored", {"score": 0.0, "rejected": "title"})
    closed = await make_job(db, "Closed", fit_score=0.8, closed=True)
    await db.flush()
    for job in (kept, zero, unscored, provisional, rejected, closed):
        await _rate(db, job.id, YES)

    result = await rating_eval(db, min_fit=0.6)

    by_band = {row.band: row for row in result.bands}
    assert (by_band["high"].n, by_band["middle"].n, by_band["low"].n) == (2, 0, 1)
    assert sum(result.sources.values()) == 3


@pytest.mark.db
async def test_rating_eval_reports_each_band_and_source(db: AsyncSession) -> None:
    for title, score, verdict, source in [
        ("Backend Engineer", 0.9, YES, RatingSource.APPLIED),
        ("Platform Engineer", 0.8, NO, RatingSource.MANUAL),
        ("Data Engineer", 0.45, MAYBE, RatingSource.MANUAL),
        ("Support Engineer", 0.1, NO, RatingSource.DISMISSED),
        ("Staff Engineer", 0.2, YES, RatingSource.MANUAL),
    ]:
        job = await make_job(db, title, fit_score=score)
        await _rate(db, job.id, verdict, source)

    result = await rating_eval(db, min_fit=0.6)

    rows = {row.band: row for row in result.bands}
    assert [row.band for row in result.bands] == ["high", "middle", "low"]
    assert (rows["high"].n, rows["high"].yes, rows["high"].maybe, rows["high"].no) == (2, 1, 0, 1)
    assert rows["high"].agree == 0.5
    assert (rows["middle"].n, rows["middle"].agree) == (1, 1.0)
    assert (rows["low"].n, rows["low"].yes, rows["low"].no, rows["low"].agree) == (2, 1, 1, 0.5)
    assert result.sources == {
        RatingSource.MANUAL: 3,
        RatingSource.APPLIED: 1,
        RatingSource.DISMISSED: 1,
    }
    # 8 pairs with differing verdicts; the score orders 5 of them like the verdicts.
    assert result.metric == 5 / 8


@pytest.mark.db
async def test_rating_eval_examples_list_the_worst_disagreements_first(db: AsyncSession) -> None:
    for title, score, verdict in [
        ("Low Yes", 0.1, YES),
        ("Lower Yes", 0.05, YES),
        ("High Yes", 0.9, YES),
        ("High No", 0.95, NO),
        ("Higher No", 0.99, NO),
        ("Low No", 0.1, NO),
        ("Middle Maybe", 0.5, MAYBE),
    ]:
        job = await make_job(db, title, fit_score=score)
        await _rate(db, job.id, verdict)
    zeroed = await make_job(db, "Prefilter Rejected", fit_score=0.0)
    record_event(db, EntityType.JOB, zeroed.id, "fit_scored", {"score": 0.0, "rejected": "title"})
    await db.flush()
    await _rate(db, zeroed.id, YES)

    result = await rating_eval(db, min_fit=0.6, examples=2)

    assert [e.job.title for e in result.rated_yes_low] == ["Lower Yes", "Low Yes"]
    assert [e.job.title for e in result.rated_no_high] == ["Higher No", "High No"]


@pytest.mark.db
async def test_rating_eval_examples_carry_the_rating_reason_and_score_reasons(
    db: AsyncSession,
) -> None:
    job = await make_job(db, "Backend Engineer", fit_score=0.2)
    record_event(
        db, EntityType.JOB, job.id, "fit_scored", {"score": 0.2, "reasons": ["Stack mismatch"]}
    )
    await db.flush()
    await save_rating(
        db,
        job.id,
        verdict=YES,
        reason="Great team",
        source=RatingSource.MANUAL,
        now=datetime.now(UTC),
    )

    result = await rating_eval(db, min_fit=0.6, examples=5)

    (example,) = result.rated_yes_low
    assert example.job.company.name == "Acme"
    assert example.reason == "Great team"
    assert example.score_reasons == ["Stack mismatch"]
    assert result.rated_no_high == []


@pytest.mark.db
async def test_rating_eval_has_no_examples_by_default(db: AsyncSession) -> None:
    job = await make_job(db, "Backend Engineer", fit_score=0.2)
    await _rate(db, job.id, YES)

    result = await rating_eval(db, min_fit=0.6)

    assert result.rated_yes_low == result.rated_no_high == []


@pytest.mark.db
async def test_hours_and_date_caps_improve_rating_eval_in_every_band(db: AsyncSession) -> None:
    prefs = Preferences(titles=["Software Engineer"], min_fit_score=0.6)
    # title, the scorer's own reply, the verdict
    rated = [
        ("Part-time Analyst", FitScore(score=0.78, part_time=True), NO),
        ("Evening Developer", FitScore(score=0.68, part_time=True), NO),
        (
            "Winter Term Intern",
            FitScore(score=0.6, date_clash="term ends before they graduate"),
            NO,
        ),
        ("Platform Engineer", FitScore(score=0.9), YES),
        ("Backend Engineer", FitScore(score=0.72), YES),
        ("Data Engineer", FitScore(score=0.66), MAYBE),
        ("Support Engineer", FitScore(score=0.45), MAYBE),
        ("Sales Engineer", FitScore(score=0.4), NO),
        ("Field Engineer", FitScore(score=0.2), YES),
    ]
    raw: dict[str, float] = {}
    capped: dict[str, float] = {}
    for title, reply, verdict in rated:
        job = await make_job(db, title)
        fit = await score_fit(
            FakeLLM({"FitScore": [reply]}),
            "fast",
            prefs=prefs,
            candidate="",
            job=job,
            company="Initech",
        )
        raw[title], capped[title] = reply.score, fit.score
        await _rate(db, job.id, verdict)
    jobs = {job.title: job for job in (await db.scalars(select(Job))).all()}

    async def evaluate(scores: dict[str, float]):
        for title, score in scores.items():
            jobs[title].fit_score = score
        await db.flush()
        return await rating_eval(db, min_fit=prefs.min_fit_score)

    before = await evaluate(raw)
    after = await evaluate(capped)

    def summary(result) -> str:
        bands = ", ".join(f"{row.band} n={row.n} agree={row.agree}" for row in result.bands)
        return f"metric={result.metric:.3f}; {bands}"

    print(f"ratings-eval before: {summary(before)}")
    print(f"ratings-eval after:  {summary(after)}")
    assert before.metric is not None
    assert after.metric is not None
    assert after.metric > before.metric
    before_agree = {row.band: row.agree for row in before.bands}
    for row in after.bands:
        assert row.agree is not None
        assert before_agree[row.band] is None or row.agree >= before_agree[row.band]


# the date_clash rule as worded before post-graduation work stopped counting as a clash
_OLD_DATE_RULE = (
    "date_clash: when the posting names a graduation window, a class year or work dates that the "
    "candidate's graduation date can't meet, say which in a few words (for example a window that "
    "starts after they graduate, or a term outside summer that falls before they finish school); "
    "otherwise leave it empty."
)


@pytest.mark.db
async def test_no_clash_after_graduation_improves_rating_eval_in_every_band(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    prefs = Preferences(titles=["Software Engineer"], min_fit_score=0.6)

    def reads_the_rule(call: LLMCall) -> FitScore:
        if "never a clash" in call.system:
            return FitScore(score=0.7)
        return FitScore(score=0.7, date_clash="term starts after they graduate")

    real_clash = FitScore(score=0.7, date_clash="fall term before they graduate")
    # title, the scorer's reply, the verdict
    rated: list[tuple[str, Reply, RatingVerdict]] = [
        ("Summer Software Intern (after graduation)", reads_the_rule, YES),
        ("Summer Platform Intern (after graduation)", reads_the_rule, YES),
        ("Fall Co-op (before graduation)", real_clash, NO),
        ("Platform Engineer", FitScore(score=0.9), YES),
        ("Data Engineer", FitScore(score=0.45), MAYBE),
        ("Sales Engineer", FitScore(score=0.4), NO),
        ("Field Engineer", FitScore(score=0.2), YES),
    ]
    jobs: dict[str, Job] = {}
    for title, _, verdict in rated:
        jobs[title] = await make_job(db, title)
        await _rate(db, jobs[title].id, verdict)

    async def evaluate(system: str):
        monkeypatch.setattr(scoring, "SYSTEM", system)
        for title, reply, _ in rated:
            fit = await score_fit(
                FakeLLM({"FitScore": [reply]}),
                "fast",
                prefs=prefs,
                candidate="",
                job=jobs[title],
                company="Initech",
            )
            jobs[title].fit_score = fit.score
        await db.flush()
        return await rating_eval(db, min_fit=prefs.min_fit_score)

    current = scoring.SYSTEM
    old = re.sub(r"date_clash:.*?leave it empty\.", _OLD_DATE_RULE, current, flags=re.DOTALL)
    before = await evaluate(old)
    after = await evaluate(current)

    def summary(result) -> str:
        bands = ", ".join(f"{row.band} n={row.n} agree={row.agree}" for row in result.bands)
        return f"metric={result.metric:.3f}; {bands}"

    print(f"ratings-eval before: {summary(before)}")
    print(f"ratings-eval after:  {summary(after)}")
    assert before.metric is not None
    assert after.metric is not None
    assert after.metric > before.metric
    before_agree = {row.band: row.agree for row in before.bands}
    for row in after.bands:
        assert row.agree is not None
        assert before_agree[row.band] is None or row.agree >= before_agree[row.band]
