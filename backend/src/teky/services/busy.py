from collections.abc import Iterable
from datetime import datetime, timedelta

from arq.connections import ArqRedis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from teky.db.models import Application, CopilotPairing
from teky.domain.applications import ApplicationStatus
from teky.services.copilot import queued_applications

# The extension asks nothing while idle and bumps last_used_at at most once a minute while it
# works, so a pairing quiet for this long isn't filling anything.
EXTENSION_ACTIVE_WITHIN = timedelta(minutes=10)

# Long enough to cover someone reading a review page before their next edit.
WEB_ACTIVE_WITHIN = timedelta(minutes=15)
WEB_ACTIVE_KEY = "teky:web-active-at"

# Jobs a restart would cut off partway through a form, an upload or a send. Others, like a
# rescore or a board poll, are safe to rerun.
_JOBS = {
    "prepare:": "preparing application {}",
    "submit:": "submitting application {}",
    "handoff:": "application {} is open in a window for the user to finish",
    "tailor:": "tailoring the resume for application {}",
    "import_resume:": "reading an uploaded resume",
    "suggest:": "suggesting outreach for application {}",
    "cron:send_outreach:": "sending outreach emails",
}


async def mark_web_active(redis: ArqRedis, now: datetime) -> None:
    await redis.set(WEB_ACTIVE_KEY, now.isoformat(), ex=WEB_ACTIVE_WITHIN)


async def web_active_at(redis: ArqRedis) -> datetime | None:
    value = await redis.get(WEB_ACTIVE_KEY)
    return None if value is None else datetime.fromisoformat(value.decode())


async def busy_reason(
    session: AsyncSession,
    in_progress_job_ids: Iterable[str],
    now: datetime,
    web_active: datetime | None = None,
) -> str | None:
    """Why restarting Teky now would cut something off, or None when it wouldn't."""
    for job_id in in_progress_job_ids:
        for prefix, reason in _JOBS.items():
            if job_id.startswith(prefix):
                return reason.format(job_id.removeprefix(prefix))
    submitting = await session.scalar(
        select(Application.id).where(Application.status == ApplicationStatus.SUBMITTING).limit(1)
    )
    if submitting is not None:
        return f"submitting application {submitting}"
    recent_pairing = await session.scalar(
        select(CopilotPairing.id)
        .where(
            CopilotPairing.revoked_at.is_(None),
            CopilotPairing.last_used_at >= now - EXTENSION_ACTIVE_WITHIN,
        )
        .limit(1)
    )
    if recent_pairing is not None and await queued_applications(session):
        return "the extension is filling an application"
    if web_active is not None and web_active >= now - WEB_ACTIVE_WITHIN:
        return f"the dashboard was used in the last {WEB_ACTIVE_WITHIN.seconds // 60} minutes"
    return None
