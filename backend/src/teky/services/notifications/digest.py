from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from teky.config import Settings
from teky.db.models import Application, Company, Job, ReviewItem
from teky.domain.applications import ApplicationStatus
from teky.domain.clock import day_start
from teky.domain.enums import NotificationKind, ReviewKind, ReviewStatus
from teky.services.notifications.outbox import notify


def _app_item(app: Application, title: str, company: str) -> dict[str, Any]:
    return {"application_id": str(app.id), "title": title, "company": company}


async def build_digest(
    session: AsyncSession, *, day_start: datetime, now: datetime
) -> dict[str, Any]:
    """What the digest says, frozen when it's scheduled so a retry sends the same thing."""
    with_job = (
        select(Application, Job.title, Company.name)
        .join(Job, Application.job_id == Job.id)
        .join(Company, Job.company_id == Company.id)
    )
    pending = await session.execute(
        with_job.join(ReviewItem, ReviewItem.subject_id == Application.id)
        .where(ReviewItem.status == ReviewStatus.PENDING, ReviewItem.kind == ReviewKind.APPLICATION)
        .order_by(ReviewItem.created_at)
    )
    submitted = await session.execute(
        with_job.where(Application.submitted_at >= day_start).order_by(Application.submitted_at)
    )
    stuck = await session.execute(
        with_job.where(Application.status == ApplicationStatus.NEEDS_HUMAN).order_by(
            Application.updated_at
        )
    )
    outreach = await session.scalar(
        select(func.count())
        .select_from(ReviewItem)
        .where(ReviewItem.status == ReviewStatus.PENDING, ReviewItem.kind == ReviewKind.OUTREACH)
    )
    since = now - timedelta(days=1)
    new_jobs = await session.scalar(
        select(func.count()).select_from(Job).where(Job.created_at >= since)
    )
    top_jobs = await session.execute(
        select(Job.title, Company.name, Job.fit_score)
        .join(Company, Job.company_id == Company.id)
        .where(Job.created_at >= since, Job.fit_score.is_not(None))
        .order_by(Job.fit_score.desc())
        .limit(5)
    )
    return {
        "date": day_start.date().isoformat(),
        "pending_reviews": [_app_item(*row) for row in pending],
        "pending_outreach": outreach or 0,
        "submitted_today": [_app_item(*row) for row in submitted],
        "needs_human": [
            _app_item(app, title, company) | {"reason": app.failure_reason}
            for app, title, company in stuck
        ],
        "new_jobs": new_jobs or 0,
        "top_new_jobs": [
            {"title": title, "company": company, "fit_score": score}
            for title, company, score in top_jobs
        ],
    }


async def schedule_digest(
    sessionmaker: async_sessionmaker[AsyncSession],
    *,
    settings: Settings,
    zone: ZoneInfo,
    now: datetime | None = None,
    gmail_lapsed: bool = False,
) -> bool:
    """Queue today's digest once the local digest hour comes; False if not due or already queued."""
    now = now or datetime.now(UTC)
    local = now.astimezone(zone)
    if local.hour != settings.digest_hour:
        return False
    async with sessionmaker() as session, session.begin():
        payload = await build_digest(session, day_start=day_start(now, zone), now=now)
        payload["gmail_lapsed"] = gmail_lapsed
        return await notify(
            session, NotificationKind.DIGEST, payload, dedupe_key=f"digest:{local.date()}"
        )
