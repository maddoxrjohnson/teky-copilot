import uuid
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta

from sqlalchemy import Date, Select, String, case, cast, exists, func, select
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.ext.asyncio import AsyncSession

from teky.db.models import Job, JobSourceRecord
from teky.domain.enums import JobSource


@dataclass(frozen=True, slots=True)
class SourceWeek:
    week_start: date
    source: JobSource
    via: str
    new_jobs: int
    passed_prefilter: int
    fit_at_least_min: int


def window_start(now: datetime, weeks: int) -> datetime:
    """Monday 00:00 UTC of the oldest ISO week the report covers, this week included."""
    today = now.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    return today - timedelta(days=today.weekday(), weeks=weeks - 1)


def _first_sources() -> Select[uuid.UUID, JobSource, str]:
    # A job can have several source rows. It counts as new through the earliest one; created_at
    # is used because seen_at moves every time a source shows the job again.
    via = case(
        (JobSourceRecord.raw["via"].astext == "board_poll", "board_poll"),
        # Sending an alert's job from the extension reuses the alert's row; its Gmail id stays.
        (
            (JobSourceRecord.raw["via"].astext == "extension")
            & ~JobSourceRecord.raw.has_key("gmail_id"),
            "extension",
        ),
        (JobSourceRecord.source == JobSource.MANUAL, "manual"),
        (JobSourceRecord.source == JobSource.ADZUNA, "adzuna"),
        # Each job list gets a row of its own.
        (
            JobSourceRecord.source == JobSource.AGGREGATOR,
            func.concat("feed:", JobSourceRecord.raw["feed"].astext),
        ),
        else_="alert",
    )
    return (
        select(
            JobSourceRecord.job_id.label("job_id"),
            JobSourceRecord.source.label("source"),
            cast(via, String).label("via"),
        )
        .ext(distinct_on(JobSourceRecord.job_id))
        .order_by(JobSourceRecord.job_id, JobSourceRecord.created_at, JobSourceRecord.id)
    )


async def source_report(
    session: AsyncSession, *, weeks: int, now: datetime, min_fit: float
) -> list[SourceWeek]:
    first = _first_sources().subquery()
    week = cast(func.date_trunc("week", func.timezone("UTC", Job.created_at)), Date)
    # The prefilter marks a rejected job with exactly 0.0; unscored jobs are null.
    passed = (Job.fit_score.is_not(None)) & (Job.fit_score != 0.0)
    rows = await session.execute(
        select(
            week.label("week_start"),
            first.c.source,
            first.c.via,
            func.count(),
            func.count().filter(passed),
            func.count().filter(passed & (Job.fit_score >= min_fit)),
        )
        .join(first, first.c.job_id == Job.id)
        .where(Job.created_at >= window_start(now, weeks), Job.created_at <= now)
        .group_by(week, first.c.source, first.c.via)
        .order_by(week, first.c.source, first.c.via)
    )
    return [SourceWeek(*row) for row in rows.all()]


async def alert_overlap(session: AsyncSession, *, since: datetime) -> tuple[int, int]:
    """Jobs that first came from an alert since then, and how many of those a poll also saw."""
    first = _first_sources().subquery()
    # The poller adds a source row only for jobs it found first; for a job already known it
    # just stamps board_seen_at.
    polled = Job.board_seen_at.is_not(None) | exists().where(
        JobSourceRecord.job_id == Job.id, JobSourceRecord.raw["via"].astext == "board_poll"
    )
    row = (
        await session.execute(
            select(func.count(), func.count().filter(polled))
            .select_from(Job)
            .join(first, first.c.job_id == Job.id)
            .where(first.c.via == "alert", Job.created_at >= since)
        )
    ).one()
    return row[0], row[1]
