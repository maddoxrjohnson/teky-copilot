import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal

from sqlalchemy import ColumnElement, and_, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from teky.db.models import Event, Job, JobRating
from teky.domain.enums import DescriptionSource, EntityType, RatingSource, RatingVerdict

# How many jobs get a hand rating before the page stops asking.
SEED_SIZE = 60

Band = Literal["high", "middle", "low"]
BANDS: tuple[Band, ...] = ("high", "middle", "low")


async def save_rating(
    session: AsyncSession,
    job_id: uuid.UUID,
    *,
    verdict: RatingVerdict,
    reason: str | None,
    source: RatingSource,
    now: datetime,
) -> JobRating:
    values = {
        "job_id": job_id,
        "verdict": verdict,
        "reason": (reason or "").strip() or None,
        "source": source,
        "rated_at": now,
    }
    new = insert(JobRating).values(**values)
    stmt = new.on_conflict_do_update(
        index_elements=[JobRating.job_id],
        # ORM onupdate doesn't fire on ON CONFLICT DO UPDATE.
        set_={k: v for k, v in values.items() if k != "job_id"} | {"updated_at": func.now()},
        # Applying or dismissing a job never overwrites what the user said by hand, and a
        # dismissed second application doesn't undo an applied one.
        where=(
            (JobRating.source != RatingSource.MANUAL) | (new.excluded.source == RatingSource.MANUAL)
        )
        & ~(
            (JobRating.source == RatingSource.APPLIED)
            & (new.excluded.source == RatingSource.DISMISSED)
        ),
    ).returning(JobRating)
    rating = await session.scalar(stmt, execution_options={"populate_existing": True})
    if rating is None:
        rating = await session.scalar(select(JobRating).where(JobRating.job_id == job_id))
    assert rating is not None
    return rating


async def manual_count(session: AsyncSession) -> int:
    """Hand ratings the eval still reads, so one the prefilter later rejects gets replaced."""
    count = await session.scalar(
        select(func.count())
        .select_from(JobRating)
        .join(Job, Job.id == JobRating.job_id)
        .where(JobRating.source == RatingSource.MANUAL, *_eval_filter())
    )
    return count or 0


def _in_band(band: Band, min_fit: float) -> ColumnElement[bool]:
    if band == "high":
        return Job.fit_score >= min_fit
    if band == "middle":
        return (Job.fit_score >= min_fit / 2) & (Job.fit_score < min_fit)
    return Job.fit_score < min_fit / 2


def band_of(score: float, min_fit: float) -> Band:
    """The same edges as `_in_band`, for a score already in hand."""
    if score >= min_fit:
        return "high"
    if score >= min_fit / 2:
        return "middle"
    return "low"


def _prefilter_rejected() -> ColumnElement[bool]:
    return (
        select(Event.id)
        .where(
            Event.entity_type == EntityType.JOB,
            Event.entity_id == Job.id,
            Event.kind == "fit_scored",
            Event.payload.has_key("rejected"),
        )
        .exists()
    )


async def next_to_rate(
    session: AsyncSession, *, min_fit: float, skip: list[uuid.UUID], rated: int
) -> tuple[Job, Band] | None:
    """An unrated scored job from the band with the fewest hand ratings that still has one."""
    if rated >= SEED_SIZE:
        return None
    counts = (
        await session.execute(
            select(*(func.count().filter(_in_band(band, min_fit)) for band in BANDS))
            .select_from(JobRating)
            .join(Job, Job.id == JobRating.job_id)
            .where(JobRating.source == RatingSource.MANUAL)
        )
    ).one()
    picks: list[tuple[int, Job, Band]] = []
    for count, band in zip(counts, BANDS, strict=True):
        stmt = (
            select(Job)
            .where(
                Job.closed_at.is_(None),
                Job.fit_score.is_not(None),
                Job.fit_provisional.is_(False),
                # Prefilter rejections are stored as 0.0 too; they are rules, not scorer output.
                (Job.fit_score > 0) | ~_prefilter_rejected(),
                ~select(JobRating.id).where(JobRating.job_id == Job.id).exists(),
                _in_band(band, min_fit),
            )
            .options(selectinload(Job.company), selectinload(Job.sources))
            .order_by(Job.posted_at.desc().nulls_last(), Job.id)
            .limit(1)
        )
        if skip:
            stmt = stmt.where(Job.id.not_in(skip))
        job = await session.scalar(stmt)
        if job is not None:
            picks.append((count, job, band))
    if not picks:
        return None
    _, job, band = min(picks, key=lambda pick: pick[0])
    return job, band


async def _latest_score_payload(session: AsyncSession, job_id: uuid.UUID) -> dict[str, Any]:
    payload = await session.scalar(
        select(Event.payload)
        .where(
            Event.entity_type == EntityType.JOB,
            Event.entity_id == job_id,
            Event.kind.in_(("fit_scored", "fit_rescored")),
        )
        .order_by(Event.id.desc())
        .limit(1)
    )
    return payload or {}


async def score_notes(session: AsyncSession, job_id: uuid.UUID) -> tuple[list[str], list[str]]:
    """The reasons and red flags the scorer gave the job last time."""
    payload = await _latest_score_payload(session, job_id)
    return list(payload.get("reasons") or []), list(payload.get("red_flags") or [])


_VERDICT_RANK = {RatingVerdict.NO: 0, RatingVerdict.MAYBE: 1, RatingVerdict.YES: 2}
_BAND_VERDICT: dict[Band, RatingVerdict] = {
    "high": RatingVerdict.YES,
    "middle": RatingVerdict.MAYBE,
    "low": RatingVerdict.NO,
}


@dataclass(frozen=True)
class BandEval:
    band: Band
    n: int
    yes: int
    maybe: int
    no: int
    agree: float | None


@dataclass(frozen=True)
class RatingExample:
    job: Job
    rating: JobRating
    band: Band
    score_reasons: list[str]
    red_flags: list[str]
    uncapped: float | None

    @property
    def reason(self) -> str | None:
        return self.rating.reason


@dataclass(frozen=True)
class RatingEval:
    bands: list[BandEval]
    sources: dict[RatingSource, int]
    metric: float | None
    rated_yes_low: list[RatingExample] = field(default_factory=list)
    rated_no_high: list[RatingExample] = field(default_factory=list)
    rated_yes_middle: list[RatingExample] = field(default_factory=list)
    rated_no_middle: list[RatingExample] = field(default_factory=list)
    # Rated jobs the eval skips, by reason, so a rating that never shows up has an explanation.
    left_out: dict[str, int] = field(default_factory=dict)


def concordance(rows: Sequence[tuple[RatingVerdict, float]]) -> float | None:
    """Share of verdict-differing pairs the score orders like the verdicts; a tie counts half."""
    total = 0.0
    pairs = 0
    for i, (verdict_a, score_a) in enumerate(rows):
        for verdict_b, score_b in rows[i + 1 :]:
            if verdict_a == verdict_b:
                continue
            pairs += 1
            if score_a == score_b:
                total += 0.5
            elif (_VERDICT_RANK[verdict_a] > _VERDICT_RANK[verdict_b]) == (score_a > score_b):
                total += 1
    return total / pairs if pairs else None


_LEFT_OUT_REASONS = (
    "not scored yet",
    "waiting for a description (only a snippet)",
    "waiting for a description",
    "rescore due",
    "ruled out by the prefilter",
)


def _eval_filter() -> tuple[ColumnElement[bool], ...]:
    return (
        Job.fit_score.is_not(None),
        Job.fit_provisional.is_(False),
        # Prefilter rejections are rules, not scorer output.
        (Job.fit_score > 0) | ~_prefilter_rejected(),
    )


async def _left_out(session: AsyncSession) -> dict[str, int]:
    result = await session.scalars(
        select(Job).join(JobRating, JobRating.job_id == Job.id).where(~and_(*_eval_filter()))
    )
    counts = dict.fromkeys(_LEFT_OUT_REASONS, 0)
    for job in result:
        if job.fit_score is None:
            reason = "not scored yet"
        elif not job.fit_provisional:
            # The only other clause of the filter.
            reason = "ruled out by the prefilter"
        elif job.description_source is DescriptionSource.SNIPPET:
            reason = "waiting for a description (only a snippet)"
        elif not job.has_description:
            reason = "waiting for a description"
        else:
            reason = "rescore due"
        counts[reason] += 1
    return {reason: n for reason, n in counts.items() if n}


async def _disagreements(
    session: AsyncSession, verdict: RatingVerdict, band: Band, *, min_fit: float, limit: int
) -> list[RatingExample]:
    """Rated jobs the scorer got most wrong in a band: lowest-scored yeses, highest-scored noes."""
    yes = verdict == RatingVerdict.YES
    order = Job.fit_score.asc() if yes else Job.fit_score.desc()
    result = await session.execute(
        select(JobRating, Job)
        .join(Job, Job.id == JobRating.job_id)
        .where(
            JobRating.verdict == verdict,
            _in_band(band, min_fit),
            *_eval_filter(),
        )
        .options(selectinload(Job.company))
        .order_by(order, Job.id)
        .limit(limit)
    )
    examples = []
    for rating, job in result.all():
        payload = await _latest_score_payload(session, job.id)
        examples.append(
            RatingExample(
                job,
                rating,
                band,
                list(payload.get("reasons") or []),
                list(payload.get("red_flags") or []),
                payload.get("uncapped"),
            )
        )
    return examples


async def rating_eval(session: AsyncSession, *, min_fit: float, examples: int = 0) -> RatingEval:
    """How well the stored fit scores agree with the ratings. Read-only."""
    result = await session.execute(
        select(JobRating.verdict, JobRating.source, Job.fit_score)
        .join(Job, Job.id == JobRating.job_id)
        .where(*_eval_filter())
    )
    rows = [(v, src, score) for v, src, score in result.all() if score is not None]
    bands = []
    for band in BANDS:
        verdicts = [v for v, _, score in rows if band_of(score, min_fit) == band]
        counts = {v: verdicts.count(v) for v in RatingVerdict}
        agree = counts[_BAND_VERDICT[band]] / len(verdicts) if verdicts else None
        bands.append(
            BandEval(
                band,
                len(verdicts),
                counts[RatingVerdict.YES],
                counts[RatingVerdict.MAYBE],
                counts[RatingVerdict.NO],
                agree,
            )
        )
    sources = {src: sum(1 for _, s, _ in rows if s == src) for src in RatingSource}
    metric = concordance([(v, score) for v, _, score in rows])
    left_out = await _left_out(session)
    if examples <= 0:
        return RatingEval(bands, sources, metric, left_out=left_out)
    return RatingEval(
        bands,
        sources,
        metric,
        await _disagreements(session, RatingVerdict.YES, "low", min_fit=min_fit, limit=examples),
        await _disagreements(session, RatingVerdict.NO, "high", min_fit=min_fit, limit=examples),
        await _disagreements(session, RatingVerdict.YES, "middle", min_fit=min_fit, limit=examples),
        await _disagreements(session, RatingVerdict.NO, "middle", min_fit=min_fit, limit=examples),
        left_out,
    )
