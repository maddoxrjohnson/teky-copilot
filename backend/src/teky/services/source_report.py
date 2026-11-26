import uuid
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from urllib.parse import parse_qs, urlsplit

from sqlalchemy import ColumnElement, Date, Select, String, case, cast, exists, func, select
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.ext.asyncio import AsyncSession

from teky.apply.adapters.boards import AshbyAdapter, GreenhouseAdapter, LeverAdapter
from teky.apply.adapters.eightfold import EightfoldAdapter
from teky.apply.adapters.ibm import IbmAdapter
from teky.apply.adapters.workday import WorkdayAdapter
from teky.db.models import Job, JobSourceRecord
from teky.domain.enums import AtsProvider, JobSource
from teky.services.descriptions import described
from teky.services.practice import QUINN_POOL, in_quinn_pool
from teky.services.workflow import company_page


@dataclass(frozen=True, slots=True)
class SourceWeek:
    week_start: date
    source: JobSource
    via: str
    new_jobs: int
    passed_prefilter: int
    fit_at_least_min: int


@dataclass(frozen=True, slots=True)
class FillableRow:
    pool: str
    source: JobSource
    via: str
    jobs: int
    company_page: int
    fillable_ats: int


@dataclass(frozen=True, slots=True)
class DescriptionMetric:
    good_fit: int
    described: int
    share: float


@dataclass(frozen=True, slots=True)
class FillableMetric:
    rows: list[FillableRow]
    since: datetime
    now: datetime
    per_week: float
    # (new, company_page, fillable_ats) per 7 days for the quinn pool, which is never scored.
    quinn_per_week: tuple[float, float, float]
    # Newest source-record sighting per pool ("user", "quinn"), None when the pool has no rows.
    newest_seen: dict[str, datetime | None]


# iCIMS and Oracle also have adapters, but practice.UNFILLABLE says they never reach a form.
_FILLABLE_ADAPTERS = (
    WorkdayAdapter,
    IbmAdapter,
    GreenhouseAdapter,
    LeverAdapter,
    AshbyAdapter,
    EightfoldAdapter,
)
FILLABLE_ATS_NAMES = tuple(adapter.name for adapter in _FILLABLE_ADAPTERS)


def _passed_prefilter() -> ColumnElement[bool]:
    # The prefilter marks a rejected job with exactly 0.0; unscored jobs are null.
    return (Job.fit_score.is_not(None)) & (Job.fit_score != 0.0)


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
    passed = _passed_prefilter()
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


def on_fillable_ats(url: str) -> bool:
    return any(adapter.matches(url) for adapter in _FILLABLE_ADAPTERS)


# Their gh_jid link redirects to their own listing and apply pages, with no Greenhouse iframe.
_UNFRAMED_HOSTS = frozenset({"stripe.com"})


def framed_greenhouse(url: str, provider: AtsProvider | None, job_id: str | None) -> bool:
    """A Greenhouse board job whose company page embeds the form, which FramedAdapter fills."""
    if provider != AtsProvider.GREENHOUSE or not job_id or not company_page(url):
        return False
    parts = urlsplit(url)
    host = parts.hostname or ""
    if any(host == h or host.endswith("." + h) for h in _UNFRAMED_HOSTS):
        return False
    return job_id in parse_qs(parts.query).get("gh_jid", [])


async def fillable_metric(
    session: AsyncSession, *, since: datetime, now: datetime, min_fit: float
) -> FillableMetric:
    """Good-fit jobs that came in during the window and link to an ATS Teky can fill.

    Greenhouse jobs embedded on a company page (gh_jid matching the Greenhouse id) count too.
    The quinn pool counts every new job: practice jobs are never scored.
    """
    first = _first_sources().subquery()
    # MATERIALIZED stops the planner flattening the CTE, which would copy the quinn-pool EXISTS
    # into the outer filter and run it twice per job.
    flagged = (
        select(
            in_quinn_pool().label("quinn"),
            (
                _passed_prefilter() & (Job.fit_score >= min_fit) & Job.fit_provisional.is_(False)
            ).label("good"),
            first.c.source,
            first.c.via,
            Job.apply_url,
            Job.ats_provider,
            Job.ats_job_id,
        )
        .join(first, first.c.job_id == Job.id)
        .where(Job.created_at >= since, Job.created_at <= now)
        .cte("flagged")
        .prefix_with("MATERIALIZED", dialect="postgresql")
    )
    rows = await session.execute(select(flagged).where(flagged.c.quinn | flagged.c.good))
    counts: dict[tuple[str, JobSource, str], list[int]] = {}
    for quinn, _good, source, via, apply_url, provider, job_id in rows.all():
        count = counts.setdefault(("quinn" if quinn else "user", source, via), [0, 0, 0])
        count[0] += 1
        count[1] += company_page(apply_url)
        count[2] += on_fillable_ats(apply_url) or framed_greenhouse(apply_url, provider, job_id)
    result = [FillableRow(*key, *count) for key, count in sorted(counts.items())]
    # A window under a week gives the raw count; scaling a day up by 7 only magnifies noise.
    days = max((now - since).total_seconds() / 86400, 7)
    scale = 7 / days
    user_fillable = sum(r.fillable_ats for r in result if r.pool == "user")
    quinn_rows = [r for r in result if r.pool == "quinn"]
    quinn_per_week = (
        sum(r.jobs for r in quinn_rows) * scale,
        sum(r.company_page for r in quinn_rows) * scale,
        sum(r.fillable_ats for r in quinn_rows) * scale,
    )
    # seen_at moves only when an ingest upserts a posting, and feeds and board polls skip the
    # ones they already know. So a pool whose newest seen_at is before `since` got nothing new in
    # the window: an ingest that ran and found nothing looks the same as one that never ran.
    is_quinn = func.coalesce(JobSourceRecord.raw["practice_pool"].astext == QUINN_POOL, False)
    seen_rows = await session.execute(
        select(is_quinn, func.max(JobSourceRecord.seen_at))
        .where(JobSourceRecord.seen_at <= now)
        .group_by(is_quinn)
    )
    newest: dict[bool, datetime] = {quinn: seen for quinn, seen in seen_rows.all()}
    newest_seen = {"user": newest.get(False), "quinn": newest.get(True)}
    return FillableMetric(result, since, now, user_fillable * scale, quinn_per_week, newest_seen)


async def description_metric(session: AsyncSession, *, min_fit: float) -> DescriptionMetric:
    """The share of open good-fit jobs that have a real description.

    Provisional scores count (a job with no description is usually provisional), and the quinn
    pool is left out because it is never scored.
    """
    row = (
        await session.execute(
            select(func.count(), func.count().filter(described())).where(
                Job.closed_at.is_(None),
                _passed_prefilter(),
                Job.fit_score >= min_fit,
                ~in_quinn_pool(),
            )
        )
    ).one()
    good_fit, with_text = row[0], row[1]
    return DescriptionMetric(good_fit, with_text, with_text / good_fit if good_fit else 0.0)
