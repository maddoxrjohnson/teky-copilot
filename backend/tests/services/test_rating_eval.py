from datetime import UTC, datetime

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from teky.db.models import Job
from teky.domain.enums import DescriptionSource, EntityType, RatingSource, RatingVerdict
from teky.llm.fake import FakeLLM
from teky.preferences import Preferences
from teky.services.events import record_event
from teky.services.ratings import band_of, concordance, rating_eval, save_rating
from teky.services.scoring import FitScore, score_fit
from tests.factories import DESCRIPTION, make_job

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


async def _eval_replies(
    db: AsyncSession, prefs: Preferences, rated, jobs: dict[str, Job], column: int
):
    for row in rated:
        fit = await score_fit(
            FakeLLM({"FitScore": [row[column]]}),
            "fast",
            prefs=prefs,
            candidate="",
            job=jobs[row[0]],
            company="Initech",
        )
        jobs[row[0]].fit_score = fit.score
    await db.flush()
    return await rating_eval(db, min_fit=prefs.min_fit_score)


def _assert_better_in_every_band(before, after) -> None:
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
async def test_rating_eval_says_why_rated_jobs_are_left_out(db: AsyncSession) -> None:
    kept = await make_job(db, "Backend Engineer", fit_score=0.9)
    unscored = await make_job(db, "Unscored")
    snippet = await make_job(db, "Snippet", fit_score=0.7, description="x" * 499 + "\u2026")
    snippet.fit_provisional = True
    snippet.description_source = DescriptionSource.SNIPPET
    bare = await make_job(db, "No Description", fit_score=0.5)
    bare.fit_provisional = True
    due = await make_job(db, "Rescore Due", fit_score=0.5, description=DESCRIPTION * 2)
    due.fit_provisional = True
    rejected = await make_job(db, "Prefilter Rejected", fit_score=0.0)
    record_event(db, EntityType.JOB, rejected.id, "fit_scored", {"score": 0.0, "rejected": "title"})
    await db.flush()
    for job in (kept, unscored, snippet, bare, due, rejected):
        await _rate(db, job.id, YES)

    result = await rating_eval(db, min_fit=0.6)

    assert result.left_out == {
        "not scored yet": 1,
        "waiting for a description (only a snippet)": 1,
        "waiting for a description": 1,
        "rescore due": 1,
        "ruled out by the prefilter": 1,
    }
    assert sum(row.n for row in result.bands) == 1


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
async def test_rating_eval_examples_stay_inside_their_band(db: AsyncSession) -> None:
    for title, score, verdict in [
        ("Middle No", 0.45, NO),
        ("Low No", 0.15, NO),
        ("Middle Yes", 0.45, YES),
        ("Low Yes", 0.1, YES),
        ("High No", 0.9, NO),
    ]:
        job = await make_job(db, title, fit_score=score)
        await _rate(db, job.id, verdict)

    result = await rating_eval(db, min_fit=0.6, examples=5)

    assert [e.job.title for e in result.rated_no_high] == ["High No"]
    assert [e.job.title for e in result.rated_yes_low] == ["Low Yes"]

    no_high_band = await rating_eval(db, min_fit=0.95, examples=5)

    assert no_high_band.rated_no_high == []


@pytest.mark.db
async def test_rating_eval_middle_band_disagreements_and_edges(db: AsyncSession) -> None:
    for title, score, verdict in [
        ("No At Edge", 0.6, NO),
        ("Yes At Low Edge", 0.3, YES),
        ("Yes Middle", 0.45, YES),
        ("No Middle", 0.45, NO),
        ("No Middle Higher", 0.5, NO),
        ("Yes Below Edge", 0.29, YES),
    ]:
        job = await make_job(db, title, fit_score=score)
        await _rate(db, job.id, verdict)

    result = await rating_eval(db, min_fit=0.6, examples=5)

    assert [(e.job.title, e.band) for e in result.rated_no_high] == [("No At Edge", "high")]
    assert [(e.job.title, e.band) for e in result.rated_yes_low] == [("Yes Below Edge", "low")]
    assert [(e.job.title, e.band) for e in result.rated_yes_middle] == [
        ("Yes At Low Edge", "middle"),
        ("Yes Middle", "middle"),
    ]
    assert [(e.job.title, e.band) for e in result.rated_no_middle] == [
        ("No Middle Higher", "middle"),
        ("No Middle", "middle"),
    ]


@pytest.mark.db
async def test_rating_eval_examples_carry_red_flags_and_uncapped(db: AsyncSession) -> None:
    capped = await make_job(db, "Capped Role", fit_score=0.1)
    record_event(
        db,
        EntityType.JOB,
        capped.id,
        "fit_scored",
        {"score": 0.1, "reasons": ["Good stack"], "red_flags": ["part-time role"], "uncapped": 0.8},
    )
    older = await make_job(db, "Older Role", fit_score=0.2)
    record_event(
        db, EntityType.JOB, older.id, "fit_scored", {"score": 0.2, "reasons": ["Stack mismatch"]}
    )
    await db.flush()
    await _rate(db, capped.id, YES)
    await _rate(db, older.id, YES)

    result = await rating_eval(db, min_fit=0.6, examples=5)

    by_title = {e.job.title: e for e in result.rated_yes_low}
    assert by_title["Capped Role"].red_flags == ["part-time role"]
    assert by_title["Capped Role"].uncapped == 0.8
    assert by_title["Older Role"].red_flags == []
    assert by_title["Older Role"].uncapped is None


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
            FitScore(score=0.6, date_clash=True, date_clash_note="term ends before they graduate"),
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

    _assert_better_in_every_band(before, after)


@pytest.mark.db
async def test_post_graduation_replies_improve_rating_eval_in_every_band(
    db: AsyncSession,
) -> None:
    prefs = Preferences(titles=["Software Engineer"], min_fit_score=0.6)

    old_clash = "term starts after they graduate"
    fall = FitScore(score=0.7, date_clash=True, date_clash_note="fall term before they graduate")
    early = FitScore(
        score=0.7, date_clash=True, date_clash_note="full-time start before they finish school"
    )
    # title, the verdict, the reply to the old prompt, the reply to the new one
    rated: list[tuple[str, RatingVerdict, FitScore, FitScore]] = [
        (
            "Summer Software Intern (after graduation)",
            YES,
            FitScore(score=0.7, date_clash=True, date_clash_note=old_clash),
            FitScore(score=0.7),
        ),
        (
            "Summer Platform Intern (after graduation)",
            YES,
            FitScore(score=0.7, date_clash=True, date_clash_note=old_clash),
            FitScore(
                score=0.7,
                date_clash_note="None - starts after graduation, which is fine",
            ),
        ),
        ("Fall Co-op (before graduation)", NO, fall, fall),
        ("Full-time Engineer (starts before graduation)", NO, early, early),
        ("Platform Engineer", YES, FitScore(score=0.9), FitScore(score=0.9)),
        ("Data Engineer", MAYBE, FitScore(score=0.45), FitScore(score=0.45)),
        ("Sales Engineer", NO, FitScore(score=0.4), FitScore(score=0.4)),
        ("Field Engineer", YES, FitScore(score=0.2), FitScore(score=0.2)),
    ]
    jobs: dict[str, Job] = {}
    for title, verdict, _, _ in rated:
        jobs[title] = await make_job(db, title)
        await _rate(db, jobs[title].id, verdict)

    before = await _eval_replies(db, prefs, rated, jobs, 2)
    after = await _eval_replies(db, prefs, rated, jobs, 3)

    _assert_better_in_every_band(before, after)


@pytest.mark.db
async def test_enrollment_and_adjacent_role_replies_improve_rating_eval_in_every_band(
    db: AsyncSession,
) -> None:
    # The replies are picked by hand, so this documents the intended movement and is circular by
    # construction; the real figure is the recheck on rated jobs.
    prefs = Preferences(titles=["Software Engineer"], min_fit_score=0.6)

    clash = FitScore(score=0.7, date_clash=True, date_clash_note="fall term before they graduate")
    # title, the verdict, the reply to the old prompt, the reply to the new one
    rated: list[tuple[str, RatingVerdict, FitScore, FitScore]] = [
        (
            "Forward Deployed Engineer Intern",
            YES,
            FitScore(
                score=0.7,
                date_clash=True,
                date_clash_note="must return to school after the internship",
            ),
            FitScore(score=0.7),
        ),
        ("Site Reliability Engineer", YES, FitScore(score=0.3), FitScore(score=0.7)),
        ("Firmware Engineer", YES, FitScore(score=0.35), FitScore(score=0.65)),
        ("Fall Co-op (before graduation)", NO, clash, clash),
        ("Sales Engineer", NO, FitScore(score=0.4), FitScore(score=0.4)),
        ("Platform Engineer", YES, FitScore(score=0.9), FitScore(score=0.9)),
        ("Data Engineer", MAYBE, FitScore(score=0.45), FitScore(score=0.45)),
    ]
    jobs: dict[str, Job] = {}
    for title, verdict, _, _ in rated:
        jobs[title] = await make_job(db, title)
        await _rate(db, jobs[title].id, verdict)

    before = await _eval_replies(db, prefs, rated, jobs, 2)
    after = await _eval_replies(db, prefs, rated, jobs, 3)

    _assert_better_in_every_band(before, after)


@pytest.mark.db
async def test_enrollment_after_graduation_replies_improve_rating_eval_in_every_band(
    db: AsyncSession,
) -> None:
    # The replies are picked by hand, so this documents the intended movement and is circular by
    # construction; the real figure is the recheck on rated jobs.
    prefs = Preferences(titles=["Software Engineer"], min_fit_score=0.6)

    # title, the verdict, the reply to the old prompt, the reply to the new one
    rated: list[tuple[str, RatingVerdict, FitScore, FitScore]] = [
        (
            "Software Intern (must be enrolled)",
            NO,
            FitScore(score=0.75),
            FitScore(
                score=0.75,
                date_clash=True,
                date_clash_note="requires current enrollment; graduated May 2016",
            ),
        ),
        ("Platform Engineer", YES, FitScore(score=0.9), FitScore(score=0.9)),
        ("Backend Engineer", YES, FitScore(score=0.8), FitScore(score=0.8)),
        ("Data Engineer", MAYBE, FitScore(score=0.45), FitScore(score=0.45)),
        ("Sales Engineer", NO, FitScore(score=0.4), FitScore(score=0.4)),
    ]
    jobs: dict[str, Job] = {}
    for title, verdict, _, _ in rated:
        jobs[title] = await make_job(db, title)
        await _rate(db, jobs[title].id, verdict)

    before = await _eval_replies(db, prefs, rated, jobs, 2)
    after = await _eval_replies(db, prefs, rated, jobs, 3)

    _assert_better_in_every_band(before, after)


@pytest.mark.db
async def test_hard_blocker_replies_improve_rating_eval_in_every_band(
    db: AsyncSession,
) -> None:
    # The replies are picked by hand, so this documents the intended movement and is circular by
    # construction; the real figure is the recheck on rated jobs.
    # The SRE (2+ years) row stands for a soft requirement the new prompt leaves unflagged.
    prefs = Preferences(titles=["Software Engineer"], min_fit_score=0.6)

    def blocker(score: float, note: str) -> FitScore:
        return FitScore(score=score, hard_blocker=True, hard_blocker_note=note)

    # title, the verdict, the reply to the old prompt, the reply to the new one
    rated: list[tuple[str, RatingVerdict, FitScore, FitScore]] = [
        (
            "Senior Engineer (10+ years)",
            NO,
            FitScore(score=0.35),
            blocker(0.35, "requires 10+ years; they have about 1"),
        ),
        (
            "Engineer (TS/SCI required)",
            NO,
            FitScore(score=0.3),
            blocker(0.3, "needs an active TS/SCI clearance"),
        ),
        (
            "Engineer, abroad",
            NO,
            FitScore(score=0.5),
            blocker(0.5, "on-site outside the US"),
        ),
        ("SRE (2+ years)", YES, FitScore(score=0.7), FitScore(score=0.7)),
        ("Platform Engineer", YES, FitScore(score=0.9), FitScore(score=0.9)),
        ("Data Engineer", MAYBE, FitScore(score=0.45), FitScore(score=0.45)),
        ("Sales Engineer", NO, FitScore(score=0.1), FitScore(score=0.1)),
    ]
    jobs: dict[str, Job] = {}
    for title, verdict, _, _ in rated:
        jobs[title] = await make_job(db, title)
        await _rate(db, jobs[title].id, verdict)

    before = await _eval_replies(db, prefs, rated, jobs, 2)
    after = await _eval_replies(db, prefs, rated, jobs, 3)

    _assert_better_in_every_band(before, after)


@pytest.mark.db
async def test_three_to_four_year_blocker_replies_improve_rating_eval_in_every_band(
    db: AsyncSession,
) -> None:
    # Circular by construction: the replies are picked by hand; the real check is ratings-eval
    # on rated jobs after a rescore.
    prefs = Preferences(titles=["Software Engineer"], min_fit_score=0.6)

    def blocker(score: float, note: str) -> FitScore:
        return FitScore(score=score, hard_blocker=True, hard_blocker_note=note)

    # title, the verdict, the reply to the old prompt, the reply to the new one
    rated: list[tuple[str, RatingVerdict, FitScore, FitScore]] = [
        (
            "Engineer (3+ years)",
            NO,
            FitScore(score=0.5),
            blocker(0.5, "requires 3+ years; they have about 1"),
        ),
        (
            "Engineer (4-7 years)",
            NO,
            FitScore(score=0.45),
            blocker(0.45, "requires 4+ years; they have about 1"),
        ),
        (
            "Engineer (3-5 years)",
            NO,
            FitScore(score=0.4),
            blocker(0.4, "requires 3+ years; they have about 1"),
        ),
        ("Engineer (0-3 years)", YES, FitScore(score=0.7), FitScore(score=0.7)),
        ("SRE (2+ years)", YES, FitScore(score=0.7), FitScore(score=0.7)),
        ("Platform Engineer", YES, FitScore(score=0.9), FitScore(score=0.9)),
        ("Data Engineer", MAYBE, FitScore(score=0.45), FitScore(score=0.45)),
        ("Sales Engineer", NO, FitScore(score=0.1), FitScore(score=0.1)),
    ]
    jobs: dict[str, Job] = {}
    for title, verdict, _, _ in rated:
        jobs[title] = await make_job(db, title)
        await _rate(db, jobs[title].id, verdict)

    before = await _eval_replies(db, prefs, rated, jobs, 2)
    after = await _eval_replies(db, prefs, rated, jobs, 3)

    _assert_better_in_every_band(before, after)
