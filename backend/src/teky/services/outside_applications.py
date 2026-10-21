"""What the user's inbox says about their applications: the "thanks for applying" email for one
they sent off without Teky, and the rejection that ends one, whoever sent it.

Recorded applications count in the dashboard and keep Teky from applying to the role again by
itself too soon. Mail about LinkedIn Easy Apply is read like any other; Teky never goes to
LinkedIn itself.
"""

import re
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal

import structlog
from pydantic import BaseModel
from sqlalchemy import func, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from teky.apply.escalation import CONFIRMATION
from teky.config import Settings
from teky.db.models import Application, Company, IngestedEmail, Job, in_flight
from teky.domain.applications import ApplicationOutcome, ApplicationStatus
from teky.domain.enums import ApplicationChannel, EntityType, JobSource
from teky.domain.jobs import JobPosting, normalize_company_name, normalize_text
from teky.ingest.gmail import Mailbox
from teky.ingest.message import MailMessage
from teky.llm.base import LLM, LLMError, LLMUnavailable
from teky.llm.untrusted import UNTRUSTED_NOTE, untrusted
from teky.network.search import mentions
from teky.services.events import record_event
from teky.services.jobs import upsert_job_from_source
from teky.services.workflow import record_outcome

log = structlog.get_logger()

PHRASES = (
    "thank you for applying",
    "thanks for applying",
    "application received",
    "received your application",
    "your application was sent",
    "application submitted",
    "thank you for your application",
    "submitting your application",
    # Good news: an interview, a phone screen, an assessment after a review.
    "interview",
    "phone screen",
    "next step",
    # Rejections. "Move forward" also catches good news, which the model sorts out.
    "other candidates",
    "not moving forward",
    "not be moving forward",
    "move forward with",
    "your candidacy",
    "not been selected",
    "position has been filled",
)
# Each one read costs a model call; a backlog drains over the next runs.
MAX_PER_RUN = 50
# A confirmation this close to a submit already on the role is most likely about that one:
# Teky's own submit, or the same application confirmed by the ATS and again by LinkedIn.
SAME_APPLICATION = timedelta(days=30)
# Teky's own submit is confirmed within minutes, under whatever title the ATS gives the job.
OWN_SUBMIT = timedelta(days=1)
# LinkedIn's Easy Apply notice, which the ATS wording doesn't cover.
_SENT = re.compile(r"your application was sent|submitting your application", re.IGNORECASE)
PROGRESS = re.compile(
    r"\binterview|phone screen|next step|reviewed your application"
    r"|move you (?:forward|to the next)",
    re.IGNORECASE,
)
REJECTION = re.compile(
    r"other candidates|not (?:be )?moving forward|not to (?:move forward|proceed)"
    r"|move forward with (?:other|another)|no longer (?:being )?consider|not been selected"
    r"|position has been filled|your candidacy",
    re.IGNORECASE,
)
_TAGS = re.compile(r"<[^>]+>")

SYSTEM = f"""\
You read one email from the user's inbox and say what it is about one of their job applications:
- "confirmation": a "thanks for applying" or "we received your application" note from a company or
  its hiring system, or a LinkedIn notice that the user's application was sent.
- "rejection": the company tells the user it won't go ahead with their application (moving forward
  with other candidates, the role was filled, not selected, removed from consideration).
- "interview": the company moves the application forward: an invitation to an interview or phone
  screen, a scheduling or booking confirmation for one, or an assessment sent after someone
  reviewed the application. An assessment every applicant gets automatically is "other".
- "other": anything else, including offers, job alerts, job recommendations and newsletters.
Give the company and the job title as the email names them, or null for either one it doesn't
name.

{UNTRUSTED_NOTE}"""


class ApplicationEmail(BaseModel):
    kind: Literal["confirmation", "rejection", "interview", "other"]
    company: str | None = None
    job_title: str | None = None


@dataclass(frozen=True, slots=True)
class Applied:
    company: str
    title: str


@dataclass(frozen=True, slots=True)
class Heard:
    """The company's answer on an application: a rejection, or a move to interviews."""

    company: str
    # Some never name the role.
    title: str | None
    outcome: ApplicationOutcome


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
    # Oldest first, so an application is on record before the answer to it is read.
    for gmail_id in [i for i in reversed(ids) if i not in seen][:MAX_PER_RUN]:
        try:
            message = await mailbox.get_message(gmail_id)
            read = await read_email(message, llm=llm, model=settings.llm_model_fast)
        except LLMUnavailable:
            # Unrecorded, so the next run asks again.
            log.warning("outside.llm_unavailable", gmail_id=gmail_id)
            continue
        except Exception:
            log.exception("outside.read_failed", gmail_id=gmail_id)
            continue
        try:
            async with sessionmaker() as session, session.begin():
                app_id = await _store(session, message, read, now=now)
        except Exception:
            # Most likely the database; the email stays unrecorded and is read again next run.
            log.exception("outside.store_failed", gmail_id=gmail_id)
            continue
        if app_id is not None:
            recorded.append(app_id)
    return recorded


async def read_email(message: MailMessage, *, llm: LLM, model: str) -> Applied | Heard | None:
    body = message.text or _TAGS.sub(" ", message.html or "")
    text = f"{message.sender_name}\n{message.subject}\n{body[:3000]}"
    readable = (CONFIRMATION, _SENT, REJECTION, PROGRESS)
    if not any(pattern.search(text) for pattern in readable):
        return None
    email = f"From: {message.sender_name} <{message.sender}>\nSubject: {message.subject}\n\n"
    email += body[:6000]
    try:
        found = await llm.structured(
            system=SYSTEM,
            messages=[{"role": "user", "content": untrusted(email, source="email")}],
            schema=ApplicationEmail,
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
    # The company has to be one the email names, whatever the model made of it.
    if found.kind == "other" or not company or not mentions(email, company):
        return None
    if found.kind == "rejection":
        return Heard(company=company, title=title or None, outcome=ApplicationOutcome.REJECTED)
    if found.kind == "interview":
        return Heard(company=company, title=title or None, outcome=ApplicationOutcome.INTERVIEW)
    return Applied(company=company, title=title) if title else None


async def _store(
    session: AsyncSession, message: MailMessage, read: Applied | Heard | None, *, now: datetime
) -> uuid.UUID | None:
    app = None
    if isinstance(read, Applied):
        app = await _record(session, message, read, at=message.date or now)
    elif isinstance(read, Heard):
        app = await _hear(session, message, read, at=message.date or now)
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


async def _hear(
    session: AsyncSession, message: MailMessage, heard: Heard, *, at: datetime
) -> Application | None:
    """Mark the application a company answered, Teky's own or one sent outside it."""
    company = await _company_named(session, heard.company)
    if company is None:
        log.info("outside.answer_unmatched", gmail_id=message.gmail_id)
        return None
    rows = await session.execute(
        select(Application, Job)
        .join(Job, Job.id == Application.job_id)
        .where(
            Job.company_id == company.id,
            Application.status == ApplicationStatus.SUBMITTED,
            Application.submitted_at <= at,
            # An offer stands; anything short of it can still end in a rejection.
            Application.outcome != ApplicationOutcome.OFFER,
        )
        .order_by(Application.submitted_at.desc())
    )
    candidates = [(app, job) for app, job in rows]
    title = normalize_text(heard.title)
    exact = [app for app, job in candidates if title and normalize_text(job.title) == title]
    # ATS titles carry extras like "- Quora (Remote)" that the email drops.
    near = [
        app
        for app, job in candidates
        if title and (title in normalize_text(job.title) or normalize_text(job.title) in title)
    ]
    named = exact or near
    # An interview only moves one still waiting; a rejection ends anything short of an offer.
    movable = (
        (ApplicationOutcome.NONE,)
        if heard.outcome is ApplicationOutcome.INTERVIEW
        else (ApplicationOutcome.NONE, ApplicationOutcome.INTERVIEW)
    )
    waiting = [app for app, _ in candidates if app.outcome in movable]
    # Without the role named, only a lone waiting application at the company is surely the one.
    app = named[0] if named else (waiting[0] if not title and len(waiting) == 1 else None)
    if app is None:
        log.info("outside.answer_unmatched", gmail_id=message.gmail_id, company=company.name)
        return None
    if app.outcome not in movable:
        return None
    await record_outcome(
        session,
        app,
        heard.outcome,
        note=f"from email: {message.subject}"[:300],
        actor="email",
    )
    kind = "rejection" if heard.outcome is ApplicationOutcome.REJECTED else "interview"
    record_event(
        session,
        EntityType.APPLICATION,
        app.id,
        f"{kind}_from_email",
        {"subject": message.subject, "sender": message.sender, "gmail_id": message.gmail_id},
    )
    log.info("outside.answer_recorded", application_id=str(app.id), outcome=heard.outcome)
    return app


async def _company_named(session: AsyncSession, name: str) -> Company | None:
    """The company an email means, though its name there is often shorter or longer than the one
    Teky keeps ("Universal Leaf" for "Universal Leaf Tobacco Company, Inc.")."""
    wanted = normalize_company_name(name)
    exact = await session.scalar(select(Company).where(Company.normalized_name == wanted))
    if exact is not None or len(wanted) < 5:
        return exact
    near = list(
        await session.scalars(
            select(Company).where(
                or_(
                    Company.normalized_name.startswith(wanted + " "),
                    func.starts_with(wanted, Company.normalized_name + " "),
                )
            )
        )
    )
    return near[0] if len(near) == 1 else None
