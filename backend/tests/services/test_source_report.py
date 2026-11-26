import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from teky.db.models import Job, JobSourceRecord
from teky.domain.enums import AtsProvider, JobSource
from teky.services.source_report import (
    SourceWeek,
    alert_overlap,
    description_metric,
    fillable_metric,
    framed_greenhouse,
    on_fillable_ats,
    source_report,
)
from tests.factories import DESCRIPTION, make_job

pytestmark = pytest.mark.db

# A Sunday: its ISO week began on Monday 2026-11-02, the one before on 2026-10-26.
NOW = datetime(2026, 11, 8, 12, tzinfo=UTC)
THIS_WEEK = NOW - timedelta(days=3)
LAST_WEEK = NOW - timedelta(days=10)
MIN_FIT = 0.6


async def add_job(
    db: AsyncSession,
    created: datetime,
    source: JobSource,
    *,
    fit: float | None = None,
    raw: dict[str, Any] | None = None,
) -> Job:
    """A job whose first source row is `source`, both created at `created`."""
    job = await make_job(db, fit_score=fit)
    await db.execute(update(Job).where(Job.id == job.id).values(created_at=created))
    await db.execute(
        update(JobSourceRecord)
        .where(JobSourceRecord.job_id == job.id)
        .values(source=source, created_at=created, raw=raw or {})
    )
    return job


async def add_source(
    db: AsyncSession, job: Job, source: JobSource, created: datetime, raw: dict[str, Any]
) -> None:
    unique = str(uuid.uuid4())
    await db.merge(
        JobSourceRecord(
            job_id=job.id,
            source=source,
            external_id=unique,
            url=f"https://example.com/{unique}",
            created_at=created,
            raw=raw,
        )
    )
    await db.flush()


def row(report: list[SourceWeek], week: str, source: JobSource, via: str) -> SourceWeek:
    (found,) = [r for r in report if (str(r.week_start), r.source, r.via) == (week, source, via)]
    return found


async def test_report_counts_new_jobs_per_week_and_source(db: AsyncSession) -> None:
    await add_job(db, THIS_WEEK, JobSource.LINKEDIN, fit=0.0)
    await add_job(db, THIS_WEEK, JobSource.LINKEDIN, fit=0.5)
    await add_job(db, THIS_WEEK, JobSource.LINKEDIN, fit=0.8)
    await add_job(db, THIS_WEEK, JobSource.LINKEDIN)
    await add_job(db, LAST_WEEK, JobSource.LINKEDIN, fit=0.8)
    await add_job(db, LAST_WEEK, JobSource.HANDSHAKE, fit=0.7)
    await add_job(db, LAST_WEEK, JobSource.MANUAL)
    # Before the window, so it isn't counted.
    await add_job(db, NOW - timedelta(days=60), JobSource.LINKEDIN, fit=0.9)

    report = await source_report(db, weeks=2, now=NOW, min_fit=MIN_FIT)

    this = row(report, "2026-11-02", JobSource.LINKEDIN, "alert")
    assert (this.new_jobs, this.passed_prefilter, this.fit_at_least_min) == (4, 2, 1)
    last = row(report, "2026-10-26", JobSource.LINKEDIN, "alert")
    assert (last.new_jobs, last.passed_prefilter, last.fit_at_least_min) == (1, 1, 1)
    assert row(report, "2026-10-26", JobSource.HANDSHAKE, "alert").new_jobs == 1
    assert row(report, "2026-10-26", JobSource.MANUAL, "manual").new_jobs == 1
    assert sum(r.new_jobs for r in report) == 7


async def test_report_splits_board_poll_from_alert(db: AsyncSession) -> None:
    await add_job(db, THIS_WEEK, JobSource.GREENHOUSE, fit=0.8, raw={"via": "board_poll"})
    await add_job(db, THIS_WEEK, JobSource.GREENHOUSE, fit=0.0, raw={"via": "board_poll"})
    await add_job(db, THIS_WEEK, JobSource.GREENHOUSE, fit=0.8, raw={"via": "extension"})
    await add_job(db, THIS_WEEK, JobSource.LINKEDIN, fit=0.8)
    await add_job(db, THIS_WEEK, JobSource.ADZUNA, fit=0.8, raw={"via": "adzuna"})
    # Polled after the alert: the job is new through the alert, not the poll.
    alerted = await add_job(db, THIS_WEEK, JobSource.INDEED, fit=0.8)
    await add_source(db, alerted, JobSource.GREENHOUSE, NOW, {"via": "board_poll"})

    report = await source_report(db, weeks=1, now=NOW, min_fit=MIN_FIT)

    polled = row(report, "2026-11-02", JobSource.GREENHOUSE, "board_poll")
    assert (polled.new_jobs, polled.passed_prefilter, polled.fit_at_least_min) == (2, 1, 1)
    assert row(report, "2026-11-02", JobSource.GREENHOUSE, "extension").new_jobs == 1
    assert row(report, "2026-11-02", JobSource.LINKEDIN, "alert").new_jobs == 1
    assert row(report, "2026-11-02", JobSource.INDEED, "alert").new_jobs == 1
    assert row(report, "2026-11-02", JobSource.ADZUNA, "adzuna").new_jobs == 1
    assert len(report) == 5


async def test_report_gives_each_feed_a_row(db: AsyncSession) -> None:
    for feed in ("simplify_new_grad", "simplify_new_grad", "simplify_internships"):
        await add_job(
            db, THIS_WEEK, JobSource.AGGREGATOR, fit=0.8, raw={"via": "feed", "feed": feed}
        )

    report = await source_report(db, weeks=1, now=NOW, min_fit=MIN_FIT)

    new_grad = row(report, "2026-11-02", JobSource.AGGREGATOR, "feed:simplify_new_grad")
    assert new_grad.new_jobs == 2
    assert (
        row(report, "2026-11-02", JobSource.AGGREGATOR, "feed:simplify_internships").new_jobs == 1
    )


async def test_overlap_counts_alert_jobs_also_polled(db: AsyncSession) -> None:
    both = await add_job(db, THIS_WEEK, JobSource.LINKEDIN)
    await add_source(db, both, JobSource.GREENHOUSE, NOW, {"via": "board_poll"})
    await add_job(db, THIS_WEEK, JobSource.INDEED)
    # Seen by the extension, not a poll.
    sent = await add_job(db, THIS_WEEK, JobSource.HANDSHAKE)
    await add_source(db, sent, JobSource.LEVER, NOW, {"via": "extension"})
    # Polled first, then also in an alert: not an alert job.
    polled = await add_job(db, THIS_WEEK, JobSource.GREENHOUSE, raw={"via": "board_poll"})
    await add_source(db, polled, JobSource.LINKEDIN, NOW, {})
    # Too old to count.
    old = await add_job(db, NOW - timedelta(days=30), JobSource.LINKEDIN)
    await add_source(db, old, JobSource.ASHBY, NOW, {"via": "board_poll"})

    assert await alert_overlap(db, since=NOW - timedelta(days=7)) == (3, 1)
    assert await alert_overlap(db, since=NOW + timedelta(days=1)) == (0, 0)


async def test_overlap_counts_alert_job_seen_on_board(db: AsyncSession) -> None:
    # The poller adds no source row for a job it already knows; it only stamps the job.
    seen = await add_job(db, THIS_WEEK, JobSource.LINKEDIN)
    seen.board_seen_at = NOW
    await add_job(db, THIS_WEEK, JobSource.INDEED)
    await db.flush()

    assert await alert_overlap(db, since=NOW - timedelta(days=7)) == (2, 1)


async def test_alert_later_sent_from_extension_stays_alert(db: AsyncSession) -> None:
    # The extension merges "via" into the alert's own row; the Gmail id shows it came by email.
    await add_job(
        db, THIS_WEEK, JobSource.LINKEDIN, fit=0.8, raw={"gmail_id": "m1", "via": "extension"}
    )

    report = await source_report(db, weeks=1, now=NOW, min_fit=MIN_FIT)

    assert [r.via for r in report] == ["alert"]


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://boards.greenhouse.io/acme/jobs/1", True),
        ("https://jobs.lever.co/acme/abc", True),
        ("https://jobs.ashbyhq.com/acme/abc", True),
        ("https://acme.wd5.myworkdayjobs.com/en-US/External/job/x_R1", True),
        ("https://acme.eightfold.ai/careers/job/1", True),
        ("https://careers-acme.icims.com/jobs/1/job", False),
        ("https://acme.fa.us2.oraclecloud.com/hcmUI/CandidateExperience/en/sites/X/job/1", False),
        ("https://example.com/careers", False),
        ("https://www.linkedin.com/jobs/view/1", False),
        ("mailto:jobs@example.com", False),
        ("", False),
    ],
)
def test_on_fillable_ats_host(url: str, expected: bool) -> None:
    assert on_fillable_ats(url) is expected


async def add_listing(
    db: AsyncSession,
    url: str,
    fit: float | None,
    *,
    created: datetime = THIS_WEEK,
    provisional: bool = False,
    raw: dict[str, Any] | None = None,
) -> Job:
    job = await add_job(db, created, JobSource.GREENHOUSE, fit=fit, raw=raw)
    await db.execute(
        update(Job).where(Job.id == job.id).values(apply_url=url, fit_provisional=provisional)
    )
    return job


async def test_fillable_metric_counts_good_fit_jobs_on_known_ats_hosts(db: AsyncSession) -> None:
    await add_listing(db, "https://boards.greenhouse.io/acme/jobs/1", 0.9)
    await add_listing(db, "https://acme.wd5.myworkdayjobs.com/en-US/X/job/y_R1", 0.8)
    await add_listing(db, "https://careers-acme.icims.com/jobs/1/job", 0.9)
    await add_listing(db, "https://example.com/careers/1", 0.9)
    await add_listing(db, "https://boards.greenhouse.io/acme/jobs/2", 0.3)
    await add_listing(db, "https://boards.greenhouse.io/acme/jobs/3", 0.9, provisional=True)
    await add_listing(
        db, "https://boards.greenhouse.io/acme/jobs/4", 0.9, created=NOW - timedelta(days=10)
    )

    week = await fillable_metric(db, since=NOW - timedelta(days=7), now=NOW, min_fit=MIN_FIT)
    assert week.per_week == 2
    assert sum(r.jobs for r in week.rows) == 4
    assert sum(r.company_page for r in week.rows) == 4
    assert sum(r.fillable_ats for r in week.rows) == 2

    fortnight = await fillable_metric(db, since=NOW - timedelta(days=14), now=NOW, min_fit=MIN_FIT)
    assert sum(r.fillable_ats for r in fortnight.rows) == 3
    assert fortnight.per_week == 1.5


@pytest.mark.parametrize(
    ("url", "provider", "job_id", "expected"),
    [
        ("https://careers.example.com/jobs?gh_jid=1", AtsProvider.GREENHOUSE, "1", True),
        ("https://careers.example.com/jobs?x=2&gh_jid=1", AtsProvider.GREENHOUSE, "1", True),
        ("https://careers.example.com/jobs?gh_jid=2", AtsProvider.GREENHOUSE, "1", False),
        ("https://careers.example.com/jobs/1", AtsProvider.GREENHOUSE, "1", False),
        ("https://careers.example.com/jobs?gh_jid=1", AtsProvider.LEVER, "1", False),
        ("https://careers.example.com/jobs?gh_jid=1", None, "1", False),
        ("https://careers.example.com/jobs?gh_jid=1", AtsProvider.GREENHOUSE, None, False),
        ("https://www.linkedin.com/jobs/view/1?gh_jid=1", AtsProvider.GREENHOUSE, "1", False),
    ],
)
def test_framed_greenhouse(
    url: str, provider: AtsProvider | None, job_id: str | None, expected: bool
) -> None:
    assert framed_greenhouse(url, provider, job_id) is expected


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://stripe.com/jobs/search?gh_jid=1", False),
        ("https://www.stripe.com/jobs/search?gh_jid=1", False),
        ("https://notstripe.com/jobs?gh_jid=1", True),
    ],
)
def test_framed_greenhouse_skips_hosts_that_do_not_frame_the_form(url: str, expected: bool) -> None:
    assert framed_greenhouse(url, AtsProvider.GREENHOUSE, "1") is expected


async def test_fillable_metric_counts_greenhouse_jobs_framed_on_company_pages(
    db: AsyncSession,
) -> None:
    cases = [
        ("https://careers.example.com/jobs?gh_jid=4321", AtsProvider.GREENHOUSE, "4321"),
        ("https://careers.example.com/jobs?gh_jid=9999", AtsProvider.GREENHOUSE, "4322"),
        ("https://careers.example.com/jobs/4323", AtsProvider.GREENHOUSE, "4323"),
        ("https://careers.example.com/jobs?gh_jid=4324", AtsProvider.LEVER, "4324"),
        ("https://www.linkedin.com/jobs/view/1?gh_jid=4325", AtsProvider.GREENHOUSE, "4325"),
        ("https://stripe.com/jobs/search?gh_jid=4326", AtsProvider.GREENHOUSE, "4326"),
    ]
    for url, provider, job_id in cases:
        job = await add_listing(db, url, 0.9)
        await db.execute(
            update(Job).where(Job.id == job.id).values(ats_provider=provider, ats_job_id=job_id)
        )

    week = await fillable_metric(db, since=NOW - timedelta(days=7), now=NOW, min_fit=MIN_FIT)

    assert sum(r.fillable_ats for r in week.rows) == 1
    assert week.per_week == 1
    assert sum(r.company_page for r in week.rows) == 5


async def test_fillable_metric_splits_the_quinn_pool(db: AsyncSession) -> None:
    await add_listing(db, "https://jobs.lever.co/acme/a", 0.9, raw={"practice_pool": "quinn"})
    await add_listing(db, "https://jobs.lever.co/acme/b", 0.9)

    metric = await fillable_metric(db, since=NOW - timedelta(days=7), now=NOW, min_fit=MIN_FIT)

    assert {(r.pool, r.fillable_ats) for r in metric.rows} == {("quinn", 1), ("user", 1)}


async def test_fillable_metric_counts_unscored_quinn_pool_jobs(db: AsyncSession) -> None:
    await add_listing(db, "https://jobs.lever.co/acme/a", None, raw={"practice_pool": "quinn"})
    await add_listing(db, "https://jobs.lever.co/acme/b", None)

    metric = await fillable_metric(db, since=NOW - timedelta(days=7), now=NOW, min_fit=MIN_FIT)

    assert {(r.pool, r.fillable_ats) for r in metric.rows} == {("quinn", 1)}
    assert metric.per_week == 0
    assert metric.quinn_per_week == (1, 1, 1)


async def test_fillable_metric_shows_a_quinn_board_poll_row(db: AsyncSession) -> None:
    raw = {"practice_pool": "quinn", "via": "board_poll"}
    await add_listing(db, "https://boards.greenhouse.io/acme/jobs/1", None, raw=raw)

    metric = await fillable_metric(db, since=NOW - timedelta(days=7), now=NOW, min_fit=MIN_FIT)

    assert [(r.pool, r.via, r.fillable_ats) for r in metric.rows] == [("quinn", "board_poll", 1)]


async def test_fillable_metric_counts_quinn_jobs_whatever_their_score(db: AsyncSession) -> None:
    quinn = {"practice_pool": "quinn"}
    await add_listing(db, "https://jobs.lever.co/acme/a", 0.0, raw=quinn)
    await add_listing(db, "https://jobs.lever.co/acme/b", 0.3, raw=quinn)
    await add_listing(db, "https://jobs.lever.co/acme/c", 0.9, provisional=True, raw=quinn)
    await add_listing(db, "https://jobs.lever.co/acme/d", None, raw=quinn)

    metric = await fillable_metric(db, since=NOW - timedelta(days=7), now=NOW, min_fit=MIN_FIT)

    assert {r.pool for r in metric.rows} == {"quinn"}
    assert metric.per_week == 0
    assert metric.quinn_per_week == (4, 4, 4)


async def test_fillable_metric_quinn_pool_keeps_the_window(db: AsyncSession) -> None:
    await add_listing(
        db,
        "https://jobs.lever.co/acme/a",
        None,
        created=NOW - timedelta(days=10),
        raw={"practice_pool": "quinn"},
    )

    metric = await fillable_metric(db, since=NOW - timedelta(days=7), now=NOW, min_fit=MIN_FIT)

    assert metric.rows == []
    assert metric.quinn_per_week == (0, 0, 0)


async def test_fillable_metric_gives_each_pool_its_newest_seen_at(db: AsyncSession) -> None:
    quinn = {"practice_pool": "quinn"}
    user_job = await add_listing(db, "https://jobs.lever.co/acme/a", 0.9)
    old_quinn = await add_listing(db, "https://jobs.lever.co/acme/b", None, raw=quinn)
    newer_quinn = await add_listing(db, "https://jobs.lever.co/acme/c", None, raw=quinn)
    future = await add_listing(db, "https://jobs.lever.co/acme/d", 0.9)
    # add_job leaves seen_at at the real clock, which is after the fixed NOW.
    for job, seen in (
        (user_job, NOW - timedelta(days=1)),
        (old_quinn, NOW - timedelta(days=10)),
        (newer_quinn, NOW - timedelta(days=9)),
        (future, NOW + timedelta(days=1)),
    ):
        await db.execute(
            update(JobSourceRecord).where(JobSourceRecord.job_id == job.id).values(seen_at=seen)
        )

    metric = await fillable_metric(db, since=NOW - timedelta(days=7), now=NOW, min_fit=MIN_FIT)

    assert metric.newest_seen == {"user": NOW - timedelta(days=1), "quinn": NOW - timedelta(days=9)}


async def test_fillable_metric_newest_seen_is_none_for_a_pool_with_no_rows(
    db: AsyncSession,
) -> None:
    user_job = await add_listing(db, "https://jobs.lever.co/acme/a", 0.9)
    future_quinn = await add_listing(
        db, "https://jobs.lever.co/acme/b", None, raw={"practice_pool": "quinn"}
    )
    # The quinn row is only in the future, so `seen_at <= now` leaves the pool with no rows.
    for job, seen in (
        (user_job, NOW - timedelta(days=1)),
        (future_quinn, NOW + timedelta(days=1)),
    ):
        await db.execute(
            update(JobSourceRecord).where(JobSourceRecord.job_id == job.id).values(seen_at=seen)
        )

    metric = await fillable_metric(db, since=NOW - timedelta(days=7), now=NOW, min_fit=MIN_FIT)

    assert metric.newest_seen == {"user": NOW - timedelta(days=1), "quinn": None}


async def test_fillable_metric_headline_counts_only_the_user_pool(db: AsyncSession) -> None:
    await add_listing(db, "https://jobs.lever.co/acme/a", 0.9, raw={"practice_pool": "quinn"})
    await add_listing(db, "https://jobs.lever.co/acme/b", 0.9)

    metric = await fillable_metric(db, since=NOW - timedelta(days=7), now=NOW, min_fit=MIN_FIT)

    assert metric.per_week == 1
    assert len(metric.rows) == 2


async def test_fillable_metric_leaves_out_the_prefilter_marker(db: AsyncSession) -> None:
    await add_listing(db, "https://boards.greenhouse.io/acme/jobs/1", 0.0)

    metric = await fillable_metric(db, since=NOW - timedelta(days=7), now=NOW, min_fit=0.0)

    assert metric.rows == []
    assert metric.per_week == 0


async def test_fillable_metric_short_window_gives_the_raw_count(db: AsyncSession) -> None:
    await add_listing(
        db, "https://boards.greenhouse.io/acme/jobs/1", 0.9, created=NOW - timedelta(hours=1)
    )

    metric = await fillable_metric(db, since=NOW - timedelta(days=1), now=NOW, min_fit=MIN_FIT)

    assert metric.per_week == 1


async def test_description_metric_counts_good_fit_jobs_with_a_real_description(
    db: AsyncSession,
) -> None:
    async def listing(fit: float, description: str | None, **kwargs: Any) -> Job:
        job = await add_listing(db, "https://boards.greenhouse.io/acme/jobs/1", fit, **kwargs)
        await db.execute(update(Job).where(Job.id == job.id).values(description=description))
        return job

    await listing(0.9, DESCRIPTION)
    await listing(0.8, "x" * 50, provisional=True)
    await listing(0.3, DESCRIPTION)
    closed = await listing(0.9, DESCRIPTION)
    await db.execute(update(Job).where(Job.id == closed.id).values(closed_at=NOW))
    await listing(0.9, DESCRIPTION, raw={"practice_pool": "quinn"})

    metric = await description_metric(db, min_fit=MIN_FIT)

    assert (metric.good_fit, metric.described, metric.share) == (2, 1, 0.5)
    assert (await description_metric(db, min_fit=0.99)).share == 0.0
