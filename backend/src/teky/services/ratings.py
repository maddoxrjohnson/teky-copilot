import uuid
from datetime import datetime
from typing import Literal

from sqlalchemy import ColumnElement, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from teky.db.models import Event, Job, JobRating
from teky.domain.enums import EntityType, RatingSource, RatingVerdict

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
    count = await session.scalar(
        select(func.count()).select_from(JobRating).where(JobRating.source == RatingSource.MANUAL)
    )
    return count or 0


def _in_band(band: Band, min_fit: float) -> ColumnElement[bool]:
    if band == "high":
        return Job.fit_score >= min_fit
    if band == "middle":
        return (Job.fit_score >= min_fit / 2) & (Job.fit_score < min_fit)
    return Job.fit_score < min_fit / 2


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


async def score_notes(session: AsyncSession, job_id: uuid.UUID) -> tuple[list[str], list[str]]:
    """The reasons and red flags the scorer gave the job last time."""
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
    payload = payload or {}
    return list(payload.get("reasons") or []), list(payload.get("red_flags") or [])
