"""Confirming a submit from the ATS's own "thanks for applying" email.

For the submits Teky couldn't watch go through: a CAPTCHA came up after the click, or the user
finished the form in a window of their own. Only those applications are looked up, and only mail
from the ATS senders (or the company's own domain) naming the company is read.
"""

import re
import uuid
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import structlog
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from teky.apply.escalation import CONFIRMATION
from teky.db.models import Application, Company, Job
from teky.domain.applications import ApplicationStatus
from teky.domain.enums import ApplicationChannel, EntityType
from teky.ingest.gmail import Mailbox
from teky.ingest.message import MailMessage
from teky.network.search import mentions
from teky.services.events import record_event
from teky.services.workflow import transition_application

log = structlog.get_logger()

ATS_SENDERS = (
    "ashbyhq.com",
    "greenhouse-mail.io",
    "greenhouse.io",
    "lever.co",
    "smartrecruiters.com",
    "myworkday.com",
)
LOOKBACK = timedelta(days=7)
# The click and the email's timestamp can be a few minutes apart either way.
SLACK = timedelta(minutes=10)
_TAGS = re.compile(r"<[^>]+>")


@dataclass(frozen=True, slots=True)
class Waiting:
    application_id: uuid.UUID
    company: str
    domain: str | None
    title: str
    since: datetime


async def awaiting_confirmation(session: AsyncSession, *, now: datetime) -> list[Waiting]:
    started = func.coalesce(Application.applied_at, Application.handed_off_at)
    rows = await session.execute(
        select(Application, Job, Company)
        .join(Job, Job.id == Application.job_id)
        .join(Company, Company.id == Job.company_id)
        .where(
            Application.channel == ApplicationChannel.ATS,
            Application.status == ApplicationStatus.NEEDS_HUMAN,
            Application.submitted_at.is_(None),
            or_(Application.applied_at.is_not(None), Application.handed_off_at.is_not(None)),
            started >= now - LOOKBACK,
        )
    )
    return [
        Waiting(
            application_id=app.id,
            company=company.name,
            domain=company.domain,
            title=job.title,
            since=min(t for t in (app.applied_at, app.handed_off_at) if t is not None),
        )
        for app, job, company in rows
    ]


def confirmation_query(waiting: Waiting) -> str:
    senders = [*ATS_SENDERS, *([waiting.domain] if waiting.domain else [])]
    company = waiting.company.replace('"', "")
    after = int((waiting.since - SLACK).timestamp())
    return f'after:{after} from:({" OR ".join(senders)}) "{company}"'


def confirms(message: MailMessage, waiting: Waiting, *, needs_title: bool) -> bool:
    if message.date is not None and message.date < waiting.since - SLACK:
        return False
    body = message.text or _TAGS.sub(" ", message.html or "")
    text = f"{message.subject}\n{body[:3000]}"
    if not CONFIRMATION.search(text) or not mentions(text, waiting.company):
        return False
    # Two applications waiting at one company: only an email naming the job tells them apart.
    return not needs_title or mentions(text, waiting.title)


async def confirm_by_email(
    sessionmaker: async_sessionmaker[AsyncSession],
    mailbox: Mailbox,
    *,
    now: datetime | None = None,
) -> list[uuid.UUID]:
    now = now or datetime.now(UTC)
    async with sessionmaker() as session:
        waiting = await awaiting_confirmation(session, now=now)
    per_company = Counter(w.company for w in waiting)
    confirmed: list[uuid.UUID] = []
    for item in waiting:
        for message_id in (await mailbox.list_message_ids(confirmation_query(item)))[:10]:
            message = await mailbox.get_message(message_id)
            if confirms(message, item, needs_title=per_company[item.company] > 1):
                if await _record(sessionmaker, item.application_id, message):
                    confirmed.append(item.application_id)
                break
    return confirmed


async def _record(
    sessionmaker: async_sessionmaker[AsyncSession], application_id: uuid.UUID, message: MailMessage
) -> bool:
    async with sessionmaker() as session, session.begin():
        app = await session.get_one(Application, application_id, with_for_update=True)
        # Something else may have settled it since the lookup.
        if app.status is not ApplicationStatus.NEEDS_HUMAN or app.submitted_at is not None:
            return False
        await transition_application(
            session,
            app,
            ApplicationStatus.SUBMITTED,
            reason=f"confirmed by email: {message.subject}",
        )
        record_event(
            session,
            EntityType.APPLICATION,
            app.id,
            "confirmed_by_email",
            {
                "subject": message.subject,
                "sender": message.sender,
                "gmail_id": message.gmail_id,
                "received_at": message.date.isoformat() if message.date else None,
            },
        )
    log.info("apply.confirmed_by_email", application_id=str(application_id))
    return True
