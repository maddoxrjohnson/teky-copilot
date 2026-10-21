"""Applications the user sent off without Teky, learned of from the "thanks for applying" email.

They count in the dashboard and keep Teky from applying to the role again by itself too soon.
Mail about LinkedIn Easy Apply is read like any other; Teky never goes to LinkedIn itself.
"""

import re
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import structlog
from pydantic import BaseModel
from sqlalchemy import func, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from teky.apply.escalation import CONFIRMATION
from teky.config import Settings
from teky.db.models import Application, Company, IngestedEmail, Job, in_flight
from teky.domain.applications import ApplicationStatus
from teky.domain.enums import ApplicationChannel, EntityType, JobSource
from teky.domain.jobs import JobPosting, normalize_company_name, normalize_text
from teky.ingest.gmail import Mailbox
from teky.ingest.message import MailMessage
from teky.llm.base import LLM, LLMError, LLMUnavailable
from teky.llm.untrusted import UNTRUSTED_NOTE, untrusted
from teky.network.search import mentions
from teky.services.events import record_event
from teky.services.jobs import upsert_job_from_source

log = structlog.get_logger()

PHRASES = (
    "thank you for applying",
    "thanks for applying",
    "application received",
    "received your application",
    "your application was sent",
    "application submitted",
)
# Each one read costs a model call; a backlog drains over the next runs.
MAX_PER_RUN = 50
# A confirmation this close to a submit already on the role is most likely about that one:
# Teky's own submit, or the same application confirmed by the ATS and again by LinkedIn.
SAME_APPLICATION = timedelta(days=30)
# Teky's own submit is confirmed within minutes, under whatever title the ATS gives the job.
OWN_SUBMIT = timedelta(days=1)
# LinkedIn's Easy Apply notice, which the ATS wording doesn't cover.
_SENT = re.compile(r"your application was sent", re.IGNORECASE)
_TAGS = re.compile(r"<[^>]+>")

SYSTEM = f"""\
You read one email from the user's inbox and say whether it confirms that the user applied for a
job: a "thanks for applying" or "we received your application" note from a company or its hiring
system, or a LinkedIn notice that the user's application was sent. Rejections, interview
invitations, assessments, job alerts, job recommendations and newsletters are not confirmations.
For a confirmation, give the company applied to and the job title as the email names them, or
null for either one the email doesn't name.

{UNTRUSTED_NOTE}"""


class Confirmation(BaseModel):
    is_application_confirmation: bool
    company: str | None = None
    job_title: str | None = None


@dataclass(frozen=True, slots=True)
class Applied:
    company: str
    title: str


def mail_url(gmail_id: str) -> str:
    return f"https://mail.google.com/mail/u/0/#all/{gmail_id}"


def outside_query(settings: Settings, lookback_days: int) -> str:
    label = settings.gmail_alert_label
    if any(ch.isspace() for ch in label):
        label = f'"{label}"'
    phrases = " OR ".join(f'"{phrase}"' for phrase in PHRASES)
    return f"newer_than:{lookback_days}d -label:{label} -from:me ({phrases})"


async def import_from_email(
    sessionmaker: async_sessionmaker[AsyncSession],
    mailbox: Mailbox,
    *,
    llm: LLM,
    settings: Settings,
    now: datetime | None = None,
    lookback_days: int = 180,
) -> list[uuid.UUID]:
    now = now or datetime.now(UTC)
    ids = await mailbox.list_message_ids(outside_query(settings, lookback_days))
    async with sessionmaker() as session:
        seen = set(
            await session.scalars(
                select(IngestedEmail.gmail_id).where(IngestedEmail.gmail_id.in_(ids))
            )
        )
    recorded: list[uuid.UUID] = []
    for gmail_id in [i for i in ids if i not in seen][:MAX_PER_RUN]:
        try:
            message = await mailbox.get_message(gmail_id)
            applied = await read_confirmation(message, llm=llm, model=settings.llm_model_fast)
        except LLMUnavailable:
            # Unrecorded, so the next run asks again.
            log.warning("outside.llm_unavailable", gmail_id=gmail_id)
            continue
        except Exception:
            log.exception("outside.read_failed", gmail_id=gmail_id)
            continue
        try:
            async with sessionmaker() as session, session.begin():
                app_id = await _store(session, message, applied, now=now)
        except Exception:
            # Most likely the database; the email stays unrecorded and is read again next run.
            log.exception("outside.store_failed", gmail_id=gmail_id)
            continue
        if app_id is not None:
            recorded.append(app_id)
    return recorded


async def read_confirmation(message: MailMessage, *, llm: LLM, model: str) -> Applied | None:
    body = message.text or _TAGS.sub(" ", message.html or "")
    text = f"{message.sender_name}\n{message.subject}\n{body[:3000]}"
    if not CONFIRMATION.search(text) and not _SENT.search(text):
        return None
    email = f"From: {message.sender_name} <{message.sender}>\nSubject: {message.subject}\n\n"
    email += body[:6000]
    try:
        found = await llm.structured(
            system=SYSTEM,
            messages=[{"role": "user", "content": untrusted(email, source="email")}],
            schema=Confirmation,
            model=model,
            cache_system=True,
        )
    except LLMUnavailable:
        raise
    except LLMError as exc:
        log.info("outside.unreadable", gmail_id=message.gmail_id, error=str(exc))
        return None
    company = (found.company or "").strip()[:300]
    title = (found.job_title or "").strip()[:500]
    if not found.is_application_confirmation or not company or not title:
        return None
    # The company has to be one the email names, whatever the model made of it.
    if not mentions(email, company):
        return None
    return Applied(company=company, title=title)


async def _store(
    session: AsyncSession, message: MailMessage, applied: Applied | None, *, now: datetime
) -> uuid.UUID | None:
    app = None
    if applied is not None:
        app = await _record(session, message, applied, at=message.date or now)
    await session.execute(
        insert(IngestedEmail)
        .values(
            gmail_id=message.gmail_id,
            source=JobSource.MANUAL,
            received_at=message.date,
            parsed_count=int(app is not None),
        )
        .on_conflict_do_nothing(index_elements=[IngestedEmail.gmail_id])
    )
    return app.id if app is not None else None


async def _record(
    session: AsyncSession, message: MailMessage, applied: Applied, *, at: datetime
) -> Application | None:
    company = await session.scalar(
        select(Company).where(Company.normalized_name == normalize_company_name(applied.company))
    )
    job = await _matching_job(session, company, applied) if company else None
    if job is not None and await _already_known(session, job, at):
        log.info("outside.already_known", gmail_id=message.gmail_id, job_id=str(job.id))
        return None
    if job is None and company is not None and await _teky_submitted(session, company, at):
        log.info("outside.teky_submit", gmail_id=message.gmail_id, company_id=str(company.id))
        return None
    if job is None:
        url = mail_url(message.gmail_id)
        job = await upsert_job_from_source(
            session,
            JobPosting(
                company_name=applied.company,
                title=applied.title,
                apply_url=url,
                source=JobSource.MANUAL,
                external_id=f"email-{message.gmail_id}",
                url=url,
                raw={"gmail_id": message.gmail_id, "subject": message.subject},
            ),
        )
    # Never went through Teky's states: it was already in when Teky heard of it.
    app = Application(
        job_id=job.id,
        status=ApplicationStatus.SUBMITTED,
        channel=ApplicationChannel.OUTSIDE,
        submitted_at=at,
        applied_at=at,
        created_at=at,
    )
    session.add(app)
    await session.flush()
    record_event(
        session,
        EntityType.APPLICATION,
        app.id,
        "recorded_from_email",
        {
            "job_id": str(job.id),
            "subject": message.subject,
            "sender": message.sender,
            "gmail_id": message.gmail_id,
            "received_at": message.date.isoformat() if message.date else None,
        },
    )
    log.info("outside.recorded", application_id=str(app.id), job_id=str(job.id))
    return app


async def _matching_job(session: AsyncSession, company: Company, applied: Applied) -> Job | None:
    # Confirmations rarely name the location, so any posting of the title will do; an open one
    # first, then the newest.
    jobs = await session.scalars(
        select(Job)
        .where(Job.company_id == company.id)
        .order_by(Job.closed_at.is_not(None), Job.created_at.desc(), Job.id)
    )
    title = normalize_text(applied.title)
    return next((job for job in jobs if normalize_text(job.title) == title), None)


async def _already_known(session: AsyncSession, job: Job, at: datetime) -> bool:
    known = await session.scalar(
        select(Application.id)
        .join(Job, Job.id == Application.job_id)
        .where(
            Job.role_key == job.role_key,
            or_(
                in_flight(),
                Application.submitted_at.between(at - SAME_APPLICATION, at + SAME_APPLICATION),
            ),
        )
        .limit(1)
    )
    return known is not None


async def _teky_submitted(session: AsyncSession, company: Company, at: datetime) -> bool:
    clicked = func.coalesce(Application.applied_at, Application.submitted_at)
    known = await session.scalar(
        select(Application.id)
        .join(Job, Job.id == Application.job_id)
        .where(
            Job.company_id == company.id,
            Application.channel != ApplicationChannel.OUTSIDE,
            clicked.between(at - OWN_SUBMIT, at + OWN_SUBMIT),
        )
        .limit(1)
    )
    return known is not None
