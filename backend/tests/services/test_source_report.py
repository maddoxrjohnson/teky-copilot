import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from teky.db.models import Job, JobSourceRecord
from teky.domain.enums import JobSource
from teky.services.source_report import SourceWeek, alert_overlap, source_report
from tests.factories import make_job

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
