"""What the user's inbox says about their applications: the "thanks for applying" email for one
they sent off without Teky, the rejection that ends one, whoever sent it, and the person at the
company who wrote back, saved as a contact along with any date they asked to hear from the user.

Recorded applications count in the dashboard and keep Teky from applying to the role again by
itself too soon. Mail about LinkedIn Easy Apply is read like any other; Teky never goes to
LinkedIn itself.

With TEKY_GMAIL_ATS_SENDERS_ONLY on, only mail from the senders in `ingest.senders` and from
companies applied to is read. LinkedIn Easy Apply notices are then not read. Mail from a company's
own address is only found once Teky knows that company's mail domain and has a submitted
application there. Mail from a listed sender that matches a phrase is still read, whatever it is
about.
"""

import re
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Literal

import structlog
from pydantic import BaseModel
from sqlalchemy import func, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from teky.apply.escalation import CONFIRMATION
from teky.config import Settings
from teky.db.models import Application, Company, Contact, IngestedEmail, Job, in_flight
from teky.domain.applications import ApplicationOutcome, ApplicationStatus, InterviewKind
from teky.domain.contacts import contact_key
from teky.domain.enums import (
    ApplicationChannel,
    ContactKind,
    EmailStatus,
    EntityType,
    JobSource,
    RatingSource,
    RatingVerdict,
)
from teky.domain.jobs import JobPosting, normalize_company_name, normalize_text
from teky.ingest import senders
from teky.ingest.gmail import Mailbox, quote_label
from teky.ingest.message import MailMessage
from teky.llm.base import LLM, LLMError, LLMUnavailable
from teky.llm.untrusted import UNTRUSTED_NOTE, untrusted
from teky.network.search import mentions
from teky.services.events import record_event
from teky.services.jobs import upsert_job_from_source
from teky.services.ratings import save_rating
from teky.services.workflow import InterviewEmail, record_interview, record_outcome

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
    # Good news: an interview, a phone screen, an assessment.
    "interview",
    "phone screen",
    "next step",
    "assessment",
    "coding challenge",
    "hackerrank",
    "codesignal",
    # Rejections. "Move forward" also catches good news, which the model sorts out.
    "other candidates",
    "not moving forward",
    "not be moving forward",
    "move forward with",
    "your candidacy",
    "not been selected",
    "position has been filled",
    # A person at the company writing back themselves, often to say "not yet, but later".
    "reviewed your resume",
    "your background",
    "great fit",
    "good fit",
    "stay in touch",
    "keep in touch",
    "encourage you to apply",
    "apply again",
)
# Each one read costs a model call; a backlog drains over the next runs.
MAX_PER_RUN = 50
# An email that can't be fetched or read stops the run, so nothing after it is read out of order;
# after this many runs in a row it's taken for one that never will be, and skipped.
MAX_READ_ATTEMPTS = 5
# Keeps the senders-only search short; Gmail's limit on the search text is undocumented.
MAX_COMPANY_DOMAINS = 50
HOSTNAME = re.compile(
    r"[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+", re.ASCII | re.IGNORECASE
)
# A confirmation this close to a submit already on the role is most likely about that one:
# Teky's own submit, or the same application confirmed by the ATS and again by LinkedIn.
SAME_APPLICATION = timedelta(days=30)
# Teky's own submit is confirmed within minutes, under whatever title the ATS gives the job.
OWN_SUBMIT = timedelta(days=1)
# LinkedIn's Easy Apply notice, which the ATS wording doesn't cover.
_SENT = re.compile(r"your application was sent|submitting your application", re.IGNORECASE)
PROGRESS = re.compile(
    r"\binterview|phone screen|next step|reviewed your application|assessment|coding challenge"
    r"|move you (?:forward|to the next)",
    re.IGNORECASE,
)
REJECTION = re.compile(
    r"other candidates|not (?:be )?moving forward|not to (?:move forward|proceed)"
    r"|move forward with (?:other|another)|no longer (?:being )?consider|not been selected"
    r"|position has been filled|your candidacy",
    re.IGNORECASE,
)
LATER = re.compile(
    r"reviewed your (?:resume|application)|your background|(?:great|good|strong) fit"
    r"|(?:stay|keep) in touch|encourage you to (?:re-?)?apply|apply again|reach (?:back )?out",
    re.IGNORECASE,
)
# Mailboxes nobody writes from in person.
_ROLE_MAILBOX = re.compile(
    r"^(?:no-?reply|do-?not-?reply|notifications?|alerts?|jobs|careers|talent|recruiting|"
    r"recruitment|hiring|hr|info|team|support|mailer|apply|applications?)\b",
    re.IGNORECASE,
)
_RECRUITING_TITLE = re.compile(
    r"recruit|talent|people|human resources|\bhr\b|sourc|campus|university relations",
    re.IGNORECASE,
)

SYSTEM = f"""\
You read one email from the user's inbox and say what it is about one of their job applications:
- "confirmation": a "thanks for applying" or "we received your application" note from a company or
  its hiring system, or a LinkedIn notice that the user's application was sent.
- "rejection": the company tells the user it won't go ahead with their application (moving forward
  with other candidates, the role was filled, not selected, removed from consideration).
- "interview": the company moves the application forward: an invitation to an interview or phone
  screen, a scheduling or booking confirmation for one, or an assessment to take now (an online
  or coding assessment, a HackerRank or CodeSignal test, a recorded video interview), even one
  every applicant gets. An email that only says assessments may come later is "other".
- "later": a person at the company writes back themselves, likes the application, but it can't
  go ahead now (the user is still in school, the program starts too soon, the next cohort or
  session is a better fit) and asks the user to apply again or get back in touch later.
- "other": anything else, including offers, job alerts, job recommendations and newsletters.
Give the company and the job title as the email names them, or null for either one it doesn't
name. For "interview" only, interview_kind is the stage: "online_assessment" (any test or
recorded video to take online), "phone_screen" (a short first call, often with a recruiter),
"technical" (a coding or technical interview with engineers), "behavioral", "onsite" (a final
round or onsite loop, in person or virtual), or "other". Give sender_title from the sender's
signature, or null.
For "later" only: check_in_on is the day the user should get back in touch, from what the email
says: the first of the month it names ("around March" next year is YYYY-03-01), a little before
any application window it gives, or null if it gives no time. note is two or three sentences on
what they said and asked the user to do, and what they said the hiring team looks for, written
about the sender in the third person.

{UNTRUSTED_NOTE}"""


class ApplicationEmail(BaseModel):
    kind: Literal["confirmation", "rejection", "interview", "later", "other"]
    interview_kind: InterviewKind | None = None
    company: str | None = None
    job_title: str | None = None
    sender_title: str | None = None
    check_in_on: date | None = None
    note: str | None = None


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
    sender_title: str | None = None
    # The stage, when it's a move to interviews.
    interview_kind: InterviewKind | None = None


@dataclass(frozen=True, slots=True)
class Later:
    """Not now, but get back in touch: from a person at the company, about an application."""

    company: str
    title: str | None
    sender_title: str | None
    check_in_on: date | None
    note: str | None


def outside_query(
    settings: Settings, lookback_days: int, company_domains: Sequence[str] = ()
) -> str:
    label = quote_label(settings.gmail_alert_label)
    phrases = " OR ".join(f'"{phrase}"' for phrase in PHRASES)
    if not settings.gmail_ats_senders_only:
        return f"newer_than:{lookback_days}d -label:{label} -from:me ({phrases})"
    # An application made outside Teky at a company Teky has never seen is then only found when
    # its mail comes from an ATS sender.
    allowed = " OR ".join(searched_senders(company_domains))
    return f"newer_than:{lookback_days}d -label:{label} -from:me from:({allowed}) ({phrases})"


def searched_senders(company_domains: Sequence[str]) -> list[str]:
    # Only plain hostnames go in, so nothing stored in the database can change what the search
    # means.
    companies = list(dict.fromkeys(d.lower() for d in company_domains if HOSTNAME.fullmatch(d)))
    return list(dict.fromkeys([*senders.APPLICATION_MAIL, *companies[:MAX_COMPANY_DOMAINS]]))


def _from_searched(message: MailMessage, allowed: Sequence[str]) -> bool:
    # Gmail's from: is loose: it also finds a display name, or a longer domain, that holds one of
    # these. The address itself decides.
    domain = message.sender_domain if "@" in message.sender else ""
    return any(domain == sender or domain.endswith(f".{sender}") for sender in allowed)


async def applied_company_domains(session: AsyncSession, *, since: datetime) -> list[str]:
    """The mail domains of companies applied to since then, the newest application first."""
    # Only applications that went in: Teky makes one for every job it matches, sent or not.
    rows = await session.scalars(
        select(Company.domain)
        .join(Job, Job.company_id == Company.id)
        .join(Application, Application.job_id == Job.id)
        .where(Company.domain.is_not(None), Application.submitted_at >= since)
        .group_by(Company.domain)
        .order_by(func.max(Application.submitted_at).desc(), Company.domain)
    )
    return [domain for domain in rows if domain]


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
    domains: list[str] = []
    allowed: list[str] | None = None
    if settings.gmail_ats_senders_only:
        async with sessionmaker() as session:
            domains = await applied_company_domains(
                session, since=now - timedelta(days=lookback_days)
            )
        allowed = searched_senders(domains)
    ids = await mailbox.list_message_ids(outside_query(settings, lookback_days, domains))
    async with sessionmaker() as session:
        seen = set(
            await session.scalars(
                select(IngestedEmail.gmail_id).where(
                    IngestedEmail.gmail_id.in_(ids),
                    or_(
                        IngestedEmail.parsed_count >= 0,
                        IngestedEmail.parsed_count <= -MAX_READ_ATTEMPTS,
                    ),
                )
            )
        )
    recorded: list[uuid.UUID] = []
    # Oldest first, so an application is on record before the answer to it is read. Anything
    # that leaves an email unread stops the run there for the same reason: a rejection read
    # before its confirmation finds no application and is never read again.
    for gmail_id in [i for i in reversed(ids) if i not in seen][:MAX_PER_RUN]:
        try:
            message = await mailbox.get_message(gmail_id)
            if allowed is not None and not _from_searched(message, allowed):
                # Kept on record like any email with nothing in it, so it isn't fetched again.
                log.info("outside.other_sender", gmail_id=gmail_id)
                read = None
            else:
                read = await read_email(message, llm=llm, model=settings.llm_model_fast)
        except LLMUnavailable:
            log.warning("outside.llm_unavailable", gmail_id=gmail_id)
            break
        except Exception as exc:
            log.exception("outside.read_failed", gmail_id=gmail_id)
            if await _read_failed(sessionmaker, gmail_id, exc):
                continue
            break
        try:
            async with sessionmaker() as session, session.begin():
                app_id = await _store(session, message, read, now=now)
        except Exception:
            # Most likely the database; the email stays unrecorded and is read again next run.
            log.exception("outside.store_failed", gmail_id=gmail_id)
            break
        if app_id is not None:
            recorded.append(app_id)
    return recorded


async def _read_failed(
    sessionmaker: async_sessionmaker[AsyncSession], gmail_id: str, exc: Exception
) -> bool:
    """Count one more failed read; True once the email is given up on."""
    # A failed read is kept as a negative parsed_count, so it isn't taken for a read email.
    stmt = insert(IngestedEmail).values(
        gmail_id=gmail_id,
        source=JobSource.MANUAL,
        parsed_count=-1,
        error=f"{type(exc).__name__}: {exc}"[:500],
    )
    try:
        async with sessionmaker() as session, session.begin():
            attempts = await session.scalar(
                stmt.on_conflict_do_update(
                    index_elements=[IngestedEmail.gmail_id],
                    set_={
                        "parsed_count": IngestedEmail.parsed_count - 1,
                        "error": stmt.excluded.error,
                        "updated_at": func.now(),
                    },
                    where=IngestedEmail.parsed_count < 0,
                ).returning(IngestedEmail.parsed_count)
            )
    except Exception:
        log.exception("outside.record_failed", gmail_id=gmail_id)
        return False
    if attempts is None or -attempts < MAX_READ_ATTEMPTS:
        return False
    log.warning("outside.skipped", gmail_id=gmail_id, attempts=-attempts)
    return True


async def read_email(
    message: MailMessage, *, llm: LLM, model: str
) -> Applied | Heard | Later | None:
    body = message.plain_text
    text = f"{message.sender_name}\n{message.subject}\n{body[:3000]}"
    readable = (CONFIRMATION, _SENT, REJECTION, PROGRESS, LATER)
    if not any(pattern.search(text) for pattern in readable):
        return None
    email = f"From: {message.sender_name} <{message.sender}>\nSubject: {message.subject}\n"
    # "Around March" means nothing without the day it was written.
    if message.date is not None:
        email += f"Date: {message.date:%Y-%m-%d}\n"
    email += "\n" + body[:6000]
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
    sender_title = (found.sender_title or "").strip()[:300] or None
    # The company has to be one the email names, whatever the model made of it.
    if found.kind == "other" or not company or not mentions(email, company):
        return None
    if found.kind in ("rejection", "interview"):
        outcome = (
            ApplicationOutcome.REJECTED
            if found.kind == "rejection"
            else ApplicationOutcome.INTERVIEW
        )
        kind = found.interview_kind or InterviewKind.OTHER
        return Heard(
            company,
            title or None,
            outcome,
            sender_title=sender_title,
            interview_kind=kind if outcome is ApplicationOutcome.INTERVIEW else None,
        )
    if found.kind == "later":
        check_in_on = found.check_in_on
        written = (message.date or datetime.now(UTC)).date()
        if check_in_on is not None and check_in_on <= written:
            check_in_on = None
        note = (found.note or "").strip()[:2000] or None
        return Later(company, title or None, sender_title, check_in_on, note)
    return Applied(company=company, title=title) if title else None


async def _store(
    session: AsyncSession,
    message: MailMessage,
    read: Applied | Heard | Later | None,
    *,
    now: datetime,
) -> uuid.UUID | None:
    at = message.date or now
    app = None
    contact = None
    if isinstance(read, Applied):
        app = await _record(session, message, read, at=at)
    elif read is not None:
        company = await _company_named(session, read.company)
        if company is None:
            log.info("outside.answer_unmatched", gmail_id=message.gmail_id)
        elif isinstance(read, Heard):
            app = await _hear(session, message, read, company, at=at)
            contact = await _save_sender(session, message, read, company, at=at)
        else:
            later = await _later_application(session, read, company, at=at)
            contact = await _save_sender(session, message, read, company, at=at)
            if later is not None:
                # Still open, as far as Teky knows: "apply again later" is no outcome.
                record_event(
                    session,
                    EntityType.APPLICATION,
                    later.id,
                    "later_from_email",
                    {
                        "subject": message.subject,
                        "sender": message.sender,
                        "gmail_id": message.gmail_id,
                        "check_in_on": read.check_in_on.isoformat() if read.check_in_on else None,
                        # What a check-in with them is about.
                        "contact_id": str(contact.id) if contact is not None else None,
                    },
                )
    stmt = insert(IngestedEmail).values(
        gmail_id=message.gmail_id,
        source=JobSource.MANUAL,
        received_at=message.date,
        parsed_count=int(app is not None or contact is not None),
    )
    await session.execute(
        stmt.on_conflict_do_update(
            index_elements=[IngestedEmail.gmail_id],
            set_={
                "received_at": stmt.excluded.received_at,
                "parsed_count": stmt.excluded.parsed_count,
                "error": None,
                "updated_at": func.now(),
            },
            # Only over a read that failed before; one already read stays as it was.
            where=IngestedEmail.parsed_count < 0,
        )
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
        url = message.gmail_url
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
    await save_rating(
        session,
        job.id,
        verdict=RatingVerdict.YES,
        reason=None,
        source=RatingSource.APPLIED,
        now=at,
    )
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
            Application.practice.is_(False),
            or_(
                in_flight(),
                Application.submitted_at.between(at - SAME_APPLICATION, at + SAME_APPLICATION),
            ),
        )
        .limit(1)
    )
    return known is not None


async def _teky_submitted(session: AsyncSession, company: Company, at: datetime) -> bool:
    # A hand-off's submit is the user's click in Teky's window, so it counts as Teky's too.
    clicked = func.coalesce(
        Application.applied_at, Application.handed_off_at, Application.submitted_at
    )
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
    session: AsyncSession, message: MailMessage, heard: Heard, company: Company, *, at: datetime
) -> Application | None:
    """Mark the application a company answered, Teky's own or one sent outside it."""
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
    # Interviewing goes on through several stages; a rejection ends anything short of an offer.
    movable = (ApplicationOutcome.NONE, ApplicationOutcome.INTERVIEW)
    waiting = [(app, job) for app, job in rows if app.outcome in movable]
    app = _the_one(waiting, heard.title)
    if app is None:
        log.info("outside.answer_unmatched", gmail_id=message.gmail_id, company=company.name)
        return None
    if heard.outcome is ApplicationOutcome.INTERVIEW:
        email = InterviewEmail(
            gmail_id=message.gmail_id, subject=message.subject[:300], sender=message.sender
        )
        await record_interview(
            session,
            app,
            heard.interview_kind or InterviewKind.OTHER,
            at=at,
            actor="email",
            note=f"from email: {message.subject}"[:300],
            email=email,
        )
        log.info("outside.answer_recorded", application_id=str(app.id), outcome=heard.outcome)
        return app
    await record_outcome(
        session,
        app,
        heard.outcome,
        note=f"from email: {message.subject}"[:300],
        actor="email",
        at=at,
    )
    record_event(
        session,
        EntityType.APPLICATION,
        app.id,
        "rejection_from_email",
        {"subject": message.subject, "sender": message.sender, "gmail_id": message.gmail_id},
    )
    log.info("outside.answer_recorded", application_id=str(app.id), outcome=heard.outcome)
    return app


def _the_one(candidates: list[tuple[Application, Job]], title: str | None) -> Application | None:
    """The application an email is about, when it can be told apart from the others."""
    if not title or not normalize_text(title):
        # Without the role named, only a lone application at the company is surely the one.
        return candidates[0][0] if len(candidates) == 1 else None
    wanted = normalize_text(title)
    exact = [app for app, job in candidates if normalize_text(job.title) == wanted]
    # ATS titles carry extras like "- Quora (Remote)" that the email drops, so a title inside
    # the other counts, but only on whole words: "Engineer" isn't in "Engineering Manager".
    near = [
        app for app, job in candidates if mentions(job.title, wanted) or mentions(wanted, job.title)
    ]
    for found in (exact, near):
        if found:
            return found[0] if len(found) == 1 else None
    return None


async def _later_application(
    session: AsyncSession, later: Later, company: Company, *, at: datetime
) -> Application | None:
    rows = await session.execute(
        select(Application, Job)
        .join(Job, Job.id == Application.job_id)
        .where(
            Job.company_id == company.id,
            Application.status == ApplicationStatus.SUBMITTED,
            Application.submitted_at <= at,
        )
        .order_by(Application.submitted_at.desc())
    )
    return _the_one([(app, job) for app, job in rows], later.title)


def _company_domain(domain: str, company: Company) -> bool:
    labels = domain.split(".")
    # hyper.co.uk as well as hyper.com and mail.hyper.com.
    if len(labels) >= 3 and labels[-2] in {"co", "com", "ac", "org", "net"}:
        label = labels[-3]
    else:
        label = labels[-2] if len(labels) >= 2 else ""
    label = label.replace("-", "")
    # Short labels turn up inside too many names.
    return len(label) >= 3 and label in company.normalized_name.replace(" ", "")


async def _save_sender(
    session: AsyncSession,
    message: MailMessage,
    read: Heard | Later,
    company: Company,
    *,
    at: datetime,
) -> Contact | None:
    """The person who wrote, as a contact at the company: someone the user can write back to."""
    name = " ".join(message.sender_name.split())[:300]
    address = message.sender.strip().lower()
    local, _, domain = address.partition("@")
    personal = (
        name
        and "@" not in name
        and local
        and not _ROLE_MAILBOX.match(local)
        and not _ROLE_MAILBOX.match(name)
        and _company_domain(domain, company)
        # "Hyper Solutions Recruiting" is the company, not a person.
        and not mentions(name, read.company)
        and not mentions(name, company.name)
    )
    if not personal:
        return None
    contact = await session.scalar(
        select(Contact).where(
            Contact.company_id == company.id, func.lower(Contact.email) == address
        )
    )
    if contact is None:
        contact = await session.scalar(
            select(Contact).where(
                Contact.company_id == company.id, Contact.normalized_name == contact_key(name)
            )
        )
    title = read.sender_title
    recruiting = title is not None and _RECRUITING_TITLE.search(title) is not None
    if contact is None:
        contact = Contact(
            company_id=company.id,
            full_name=name,
            normalized_name=contact_key(name),
            title=title,
            kind=ContactKind.RECRUITER if recruiting else ContactKind.OTHER,
            source="email",
            confidence=1.0,
        )
        session.add(contact)
    # Whatever the user corrected stays; the email only fills what's missing then.
    edited = contact.edited_at is not None
    # They wrote from it, which beats any guess.
    if not contact.email or not edited:
        contact.email = address
        contact.email_status = EmailStatus.VERIFIED
        contact.email_confidence = 1.0
    if title and (contact.title is None or not edited):
        contact.title = title
    if recruiting and not edited and contact.kind is ContactKind.OTHER:
        contact.kind = ContactKind.RECRUITER
    if "email" not in contact.source.split(","):
        contact.source = ",".join(["email", *filter(None, contact.source.split(","))])[:100]
    contact.confidence = 1.0
    if contact.replied_at is None or contact.replied_at < at:
        contact.replied_at = at
    event = "saved_from_email"
    if isinstance(read, Later):
        if read.check_in_on is not None:
            contact.check_in_on = read.check_in_on
            event = "check_in_from_email"
        if read.note:
            contact.check_in_note = read.note
            contact.notes = contact.notes or read.note
    await session.flush()
    record_event(
        session,
        EntityType.CONTACT,
        contact.id,
        event,
        {
            "subject": message.subject,
            "sender": message.sender,
            "gmail_id": message.gmail_id,
            "check_in_on": contact.check_in_on.isoformat() if contact.check_in_on else None,
        },
    )
    log.info("outside.contact_saved", contact_id=str(contact.id), company_id=str(company.id))
    return contact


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
