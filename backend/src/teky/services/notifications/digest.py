from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from teky.config import Settings
from teky.db.models import Application, Company, Event, Job, Notification, ReviewItem
from teky.domain.applications import WITH_A_PERSON, ApplicationStatus
from teky.domain.clock import day_start
from teky.domain.enums import (
    EntityType,
    NotificationKind,
    NotificationStatus,
    ReviewKind,
    ReviewStatus,
)
from teky.services.notifications.outbox import notify


def _app_item(app: Application, title: str, company: str) -> dict[str, Any]:
    return {"application_id": str(app.id), "title": title, "company": company}


async def _held_alerts(session: AsyncSession) -> dict[str, Any]:
    held = await session.scalars(
        select(Notification)
        .where(
            Notification.status == NotificationStatus.PENDING,
            Notification.kind != NotificationKind.DIGEST,
        )
        .order_by(Notification.created_at, Notification.id)
    )
    notes = list(held)
    return {
        "alert_ids": [str(note.id) for note in notes],
        # Needs-you alerts aren't repeated: the digest lists every application still stuck.
        "alerts": [
            {"kind": note.kind.value, "payload": note.payload}
            for note in notes
            if note.kind is not NotificationKind.NEEDS_HUMAN
        ],
    }


async def build_digest(
    session: AsyncSession, *, day_start: datetime, now: datetime, alerts: bool = False
) -> dict[str, Any]:
    """What the digest says, frozen when it's scheduled so a retry sends the same thing."""
    with_job = (
        select(Application, Job.title, Company.name)
        .join(Job, Application.job_id == Job.id)
        .join(Company, Job.company_id == Company.id)
        .where(Application.practice.is_(False))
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
        with_job.where(Application.status.in_(WITH_A_PERSON)).order_by(Application.updated_at)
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
    # By prepare runs, not creation, so a practice run prepared again today counts too.
    prepared = select(Event.entity_id).where(
        Event.entity_type == EntityType.APPLICATION,
        Event.kind.in_(("form_prepared", "prepare_failed")),
        Event.created_at >= since,
    )
    by_status = await session.execute(
        select(Application.status, func.count())
        .where(Application.practice.is_(True), Application.id.in_(prepared))
        .group_by(Application.status)
    )
    practice: dict[ApplicationStatus, int] = {status: count for status, count in by_status}
    top_jobs = await session.execute(
        select(Job.title, Company.name, Job.fit_score)
        .join(Company, Job.company_id == Company.id)
        .where(Job.created_at >= since, Job.fit_score.is_not(None))
        .order_by(Job.fit_score.desc())
        .limit(5)
    )
    held = await _held_alerts(session) if alerts else {}
    return held | {
        "date": day_start.date().isoformat(),
        "pending_reviews": [_app_item(*row) for row in pending],
        "pending_outreach": outreach or 0,
        "submitted_today": [_app_item(*row) for row in submitted],
        "needs_human": [
            _app_item(app, title, company) | {"reason": app.failure_reason, "status": app.status}
            for app, title, company in stuck
        ],
        "practice": {
            "total": sum(practice.values()),
            "reached_review": practice.get(ApplicationStatus.PENDING_REVIEW, 0),
            "needs_human": sum(practice.get(s, 0) for s in WITH_A_PERSON),
            "failed": practice.get(ApplicationStatus.FAILED, 0),
        },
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
        payload = await build_digest(
            session,
            day_start=day_start(now, zone),
            now=now,
            alerts=settings.notify_digest_only,
        )
        payload["gmail_lapsed"] = gmail_lapsed
        return await notify(
            session, NotificationKind.DIGEST, payload, dedupe_key=f"digest:{local.date()}"
        )
