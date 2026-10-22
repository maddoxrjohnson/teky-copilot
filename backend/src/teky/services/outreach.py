import asyncio
import random
import re
import uuid
from collections import defaultdict
from collections.abc import Collection, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from email.message import EmailMessage
from email.utils import formataddr, parseaddr
from enum import StrEnum
from typing import Literal, Protocol
from zoneinfo import ZoneInfo

import structlog
from sqlalchemy import ColumnElement, and_, exists, func, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import aliased

from teky.config import Settings
from teky.db.locks import Lock
from teky.db.models import (
    Application,
    Company,
    Contact,
    Event,
    Job,
    OAuthCredential,
    OutreachDraft,
    ResumeVersion,
    ReviewItem,
)
from teky.domain.clock import day_start
from teky.domain.enums import (
    ContactKind,
    EmailStatus,
    EntityType,
    NotificationKind,
    OutreachChannel,
    ReviewKind,
    ReviewStatus,
)
from teky.domain.outreach import UNSENT, OutreachKind, OutreachStatus, channel_for
from teky.ingest.gmail import LAPSED, PROVIDER, SEND_SCOPE, SentMessage, ThreadMessage
from teky.llm.base import LLM
from teky.network.drafting import (
    Brief,
    DraftResult,
    Earlier,
    Recipient,
    Writing,
    check_draft,
    write_outreach,
)
from teky.network.schedule import NoSlot, add_business_days, in_hours, next_slot
from teky.preferences import Preferences
from teky.resume.models import MasterResume
from teky.resume.verify import squash_spaces
from teky.services.contacts import candidate_school
from teky.services.events import record_event
from teky.services.notifications import notify
from teky.services.workflow import clip, transition_outreach

log = structlog.get_logger()

EDITABLE = frozenset({OutreachStatus.DRAFT, OutreachStatus.PENDING_REVIEW})
# Sends already planned or made; each holds a slot of its day's cap.
_BOOKED = (
    OutreachStatus.SCHEDULED,
    OutreachStatus.SENDING,
    OutreachStatus.SENT,
    OutreachStatus.REPLIED,
    OutreachStatus.BOUNCED,
    OutreachStatus.FAILED,
)
_STUCK_AFTER = timedelta(minutes=15)
# A send this far past its slot (the worker was down, or Gmail was disconnected) gets a new
# slot instead of going out in a burst with everything else that piled up.
LATE_AFTER = timedelta(minutes=15)
# Below this, an address nobody could verify is a guess the reviewer has to accept knowingly.
_SHAKY_CONFIDENCE = 0.5
CHECK_EVERY = timedelta(minutes=30)
# A thread with no answer by then won't get one worth tracking.
TRACK_FOR = timedelta(days=45)
_RECONNECT = "run `teky auth gmail` again and allow sending"

Verdict = Literal["ours", "reply", "auto_reply", "bounce"]


class OutreachError(Exception):
    pass


class GmailSendBlocked(OutreachError):
    pass


class DraftLocked(OutreachError):
    pass


class CannotDraft(OutreachError):
    pass


class UnacknowledgedWarnings(OutreachError):
    def __init__(self, warnings: Sequence[str]) -> None:
        super().__init__(f"confirm these in the draft before approving: {'; '.join(warnings)}")
        self.extra = {"warnings": list(warnings)}


class OutreachMail(Protocol):
    async def send(self, message: EmailMessage, *, thread_id: str | None = None) -> SentMessage: ...
    async def get_thread(self, thread_id: str) -> list[ThreadMessage]: ...
    async def list_message_ids(self, query: str) -> list[str]: ...


async def send_blocker(session: AsyncSession) -> str | None:
    row = (
        await session.execute(
            select(OAuthCredential.scopes, OAuthCredential.expired_at).where(
                OAuthCredential.provider == PROVIDER
            )
        )
    ).first()
    if row is None:
        return "Gmail isn't connected, so outreach email can't be sent; run `teky auth gmail`"
    scopes, expired_at = row
    if expired_at is not None:
        return LAPSED
    if SEND_SCOPE not in scopes:
        return f"the Gmail connection wasn't allowed to send mail; {_RECONNECT}"
    return None


# Drafting


def _shared_school(contact: Contact, kind: OutreachKind, school: str | None) -> str | None:
    if school is None:
        return None
    if kind is OutreachKind.ALUMNI_EMAIL or contact.alumni or contact.kind is ContactKind.ALUMNI:
        return school
    about = f"{contact.title or ''} {contact.notes or ''}".casefold()
    return school if school.casefold() in about else None


async def _brief(
    session: AsyncSession,
    contact: Contact,
    kind: OutreachKind,
    *,
    app: Application | None,
    master: MasterResume,
    settings: Settings,
    earlier: Earlier | None = None,
) -> Brief:
    company = await session.get_one(Company, contact.company_id)
    title, description, company_name, focus = "", None, company.name, []
    if app is not None:
        job = await session.get_one(Job, app.job_id)
        job_company = await session.get_one(Company, job.company_id)
        title, description, company_name = job.title, job.description, job_company.name
        if app.resume_version_id is not None:
            version = await session.get_one(ResumeVersion, app.resume_version_id)
            focus = list(version.source_fact_ids)
    return Brief(
        kind=kind,
        job_title=title,
        company=company_name,
        description=description,
        recipient=Recipient(contact.full_name, contact.title, contact.kind, company.name),
        candidate_name=master.contact.name,
        shared_school=_shared_school(contact, kind, candidate_school(settings, master)),
        focus_fact_ids=focus,
        earlier=earlier,
    )


def _check_reachable(contact: Contact, kind: OutreachKind) -> None:
    if channel_for(kind) is OutreachChannel.LINKEDIN:
        if not contact.linkedin_url:
            # The extension inserts drafts on the person's profile page; without one it has
            # nowhere to go.
            raise CannotDraft(f"{contact.full_name} has no LinkedIn profile on file")
        return
    if not contact.email:
        raise CannotDraft(f"{contact.full_name} has no email address")
    if contact.email_status is EmailStatus.INVALID:
        raise CannotDraft(f"{contact.email} is marked invalid (it bounced or failed a check)")


def _summary(violations: Sequence[str]) -> str:
    # Also a review item's reason, which isn't set through a transition.
    return clip(f"check before sending: {'; '.join(violations)}")


async def _check_draftable(
    session: AsyncSession, app: Application, contact: Contact, kind: OutreachKind
) -> None:
    if kind is OutreachKind.FOLLOW_UP_EMAIL:
        raise CannotDraft("follow-ups are drafted by Teky once a sent email goes unanswered")
    if kind is OutreachKind.CHECK_IN_EMAIL:
        raise CannotDraft("check-ins are drafted by Teky on the day the contact gave")
    job = await session.get_one(Job, app.job_id)
    if contact.company_id != job.company_id:
        raise CannotDraft(f"{contact.full_name} doesn't work at this job's company")
    _check_reachable(contact, kind)


def _new_draft(app: Application, contact: Contact, kind: OutreachKind) -> OutreachDraft:
    draft = OutreachDraft(
        contact_id=contact.id, application_id=app.id, channel=channel_for(kind), kind=kind
    )
    _address(draft, contact)
    return draft


async def draft_for_application(
    session: AsyncSession,
    app: Application,
    contact: Contact,
    kind: OutreachKind,
    *,
    llm: LLM,
    master: MasterResume,
    settings: Settings,
    note_chars: int,
) -> OutreachDraft:
    await _check_draftable(session, app, contact, kind)
    brief = await _brief(session, contact, kind, app=app, master=master, settings=settings)
    result = await write_outreach(
        llm, master, brief, model=settings.llm_model_smart, note_chars=note_chars
    )
    return await _store(session, _new_draft(app, contact, kind), result)


async def draft_outside_transaction(
    sessionmaker: async_sessionmaker[AsyncSession],
    application_id: uuid.UUID,
    contact_id: uuid.UUID,
    kind: OutreachKind,
    *,
    llm: LLM,
    master: MasterResume,
    settings: Settings,
    prefs: Preferences,
    event: tuple[str, dict[str, object]] | None = None,
) -> uuid.UUID:
    # For the worker: the smart model can take a minute, and no transaction waits on it.
    async with sessionmaker() as session:
        app = await session.get_one(Application, application_id)
        contact = await session.get_one(Contact, contact_id)
        await _check_draftable(session, app, contact, kind)
        brief = await _brief(session, contact, kind, app=app, master=master, settings=settings)
    result = await write_outreach(
        llm,
        master,
        brief,
        model=settings.llm_model_smart,
        note_chars=prefs.outreach.connection_note_chars,
    )
    async with sessionmaker() as session, session.begin():
        app = await session.get_one(Application, application_id)
        contact = await session.get_one(Contact, contact_id, with_for_update=True)
        # The contact may have changed (a bounce, an edit) while the model was writing.
        await _check_draftable(session, app, contact, kind)
        draft = await _store(session, _new_draft(app, contact, kind), result)
        if event is not None:
            record_event(session, EntityType.OUTREACH, draft.id, event[0], event[1])
        return draft.id


def _address(draft: OutreachDraft, contact: Contact) -> None:
    if draft.channel is OutreachChannel.EMAIL:
        draft.to_email, draft.to_name = contact.email, contact.full_name


async def _store(session: AsyncSession, draft: OutreachDraft, result: DraftResult) -> OutreachDraft:
    draft.subject = result.subject
    draft.body = result.body
    draft.fact_ids = result.fact_ids
    draft.violations = result.violations
    if draft.id is None:
        session.add(draft)
    await session.flush()
    record_event(
        session,
        EntityType.OUTREACH,
        draft.id,
        "drafted",
        {
            "kind": draft.kind,
            "attempts": result.attempts,
            "fact_ids": result.fact_ids,
            "violations": result.violations,
        },
    )
    reason = _summary(result.violations) if result.violations else None
    return await transition_outreach(session, draft, OutreachStatus.PENDING_REVIEW, reason=reason)


async def edit_draft(
    session: AsyncSession,
    draft: OutreachDraft,
    *,
    subject: str | None,
    body: str | None,
    master: MasterResume,
    settings: Settings,
    note_chars: int,
    actor: str = "human",
) -> OutreachDraft:
    await session.refresh(draft, with_for_update=True)
    if draft.status not in EDITABLE:
        raise DraftLocked(f"outreach draft {draft.id} is {draft.status} and can't be edited")
    contact = await session.get_one(Contact, draft.contact_id)
    changed = []
    # A follow-up keeps the thread's subject; Gmail starts a new thread when it differs.
    follow_up = draft.kind is OutreachKind.FOLLOW_UP_EMAIL
    if subject is not None and subject != draft.subject and not follow_up:
        draft.subject = squash_spaces(subject) or None
        changed.append("subject")
    if body is not None and body != draft.body:
        draft.body = body.strip()
        changed.append("body")
    email = draft.channel is OutreachChannel.EMAIL
    current = (contact.email or "").casefold()
    if email and not follow_up and (draft.to_email or "").casefold() != current:
        # The reviewer is looking at it again, so it can take the contact's current address.
        _address(draft, contact)
        changed.append("to_email")
    if not changed:
        return draft

    app = await session.get(Application, draft.application_id) if draft.application_id else None
    kind = draft.kind or (
        OutreachKind.LINKEDIN_MESSAGE
        if draft.channel is OutreachChannel.LINKEDIN
        else OutreachKind.RECRUITER_EMAIL
    )
    earlier = await _earlier(session, draft)
    brief = await _brief(
        session, contact, kind, app=app, master=master, settings=settings, earlier=earlier
    )
    writing = Writing(subject=draft.subject, body=draft.body, fact_ids=list(draft.fact_ids))
    draft.violations = check_draft(master, brief, writing, note_chars=note_chars)
    record_event(
        session,
        EntityType.OUTREACH,
        draft.id,
        "edited",
        {"fields": changed, "violations": draft.violations, "actor": actor},
    )
    item = await session.scalar(
        select(ReviewItem).where(
            ReviewItem.subject_id == draft.id, ReviewItem.status == ReviewStatus.PENDING
        )
    )
    if item is not None:
        item.reason = _summary(draft.violations) if draft.violations else None
    await session.flush()
    return draft


async def _earlier(session: AsyncSession, draft: OutreachDraft) -> Earlier | None:
    if draft.follow_up_of_id is None:
        return None
    original = await session.get_one(OutreachDraft, draft.follow_up_of_id)
    return Earlier(original.subject, original.body)


# Scheduling


def _local_day(moment: datetime, zone: ZoneInfo) -> date:
    return moment.astimezone(zone).date()


async def _booked(
    session: AsyncSession, zone: ZoneInfo, now: datetime, *, excluding: uuid.UUID | None = None
) -> dict[date, list[datetime]]:
    when = func.coalesce(OutreachDraft.send_claimed_at, OutreachDraft.scheduled_for)
    stmt = select(when).where(
        OutreachDraft.channel == OutreachChannel.EMAIL,
        OutreachDraft.status.in_(_BOOKED),
        when >= day_start(now, zone),
    )
    if excluding is not None:
        stmt = stmt.where(OutreachDraft.id != excluding)
    booked: dict[date, list[datetime]] = defaultdict(list)
    for moment in await session.scalars(stmt):
        booked[_local_day(moment, zone)].append(moment)
    return booked


async def _lock_slots(session: AsyncSession) -> None:
    # Serializes every count-then-book, so two approvals can't both take a day's last slot.
    await session.execute(select(func.pg_advisory_xact_lock(Lock.SEND_CAP)))


async def _slot(
    session: AsyncSession,
    draft: OutreachDraft,
    prefs: Preferences,
    now: datetime,
    rng: random.Random,
) -> datetime:
    booked = await _booked(session, prefs.zone, now, excluding=draft.id)
    return next_slot(
        now,
        zone=prefs.zone,
        hours=prefs.outreach,
        cap=prefs.daily_caps.outreach_per_day,
        booked=booked,
        rng=rng,
    )


async def schedule_email(
    session: AsyncSession,
    draft: OutreachDraft,
    *,
    prefs: Preferences,
    now: datetime | None = None,
    rng: random.Random | None = None,
) -> OutreachDraft:
    """Give an approved email its send time. A LinkedIn draft stays approved for the extension."""
    now = now or datetime.now(UTC)
    await _lock_slots(session)
    await session.refresh(draft, with_for_update=True)
    if draft.channel is not OutreachChannel.EMAIL or draft.status is not OutreachStatus.APPROVED:
        return draft
    try:
        draft.scheduled_for = await _slot(session, draft, prefs, now, rng or random.Random())
    except NoSlot as exc:
        raise OutreachError(str(exc)) from exc
    record_event(
        session,
        EntityType.OUTREACH,
        draft.id,
        "scheduled",
        {"scheduled_for": draft.scheduled_for.isoformat()},
    )
    return await transition_outreach(session, draft, OutreachStatus.SCHEDULED)


async def schedule_approved(
    session: AsyncSession, *, prefs: Preferences, now: datetime | None = None
) -> list[uuid.UUID]:
    """Approved emails left without a send time (the approval saw no preferences, say)."""
    ids = await session.scalars(
        select(OutreachDraft.id).where(
            OutreachDraft.channel == OutreachChannel.EMAIL,
            OutreachDraft.status == OutreachStatus.APPROVED,
        )
    )
    done = []
    for draft_id in list(ids):
        draft = await session.get_one(OutreachDraft, draft_id)
        try:
            await schedule_email(session, draft, prefs=prefs, now=now)
        except OutreachError as exc:
            log.warning("outreach.unschedulable", draft_id=str(draft_id), reason=str(exc))
            continue
        done.append(draft_id)
    return done


# Sending


class SendOutcome(StrEnum):
    SENT = "sent"
    # Today's cap is used up; it moved to the next free slot.
    RESCHEDULED = "rescheduled"
    CANCELLED = "cancelled"
    FAILED = "failed"


@dataclass(slots=True)
class SendReport:
    outcomes: dict[uuid.UUID, SendOutcome] = field(default_factory=dict)
    blocked: str | None = None

    def count(self, outcome: SendOutcome) -> int:
        return sum(1 for o in self.outcomes.values() if o is outcome)


@dataclass(frozen=True, slots=True)
class _Outgoing:
    draft_id: uuid.UUID
    message: EmailMessage
    thread_id: str | None


def build_email(draft: OutreachDraft, *, in_reply_to: str | None) -> EmailMessage:
    assert draft.to_email is not None
    message = EmailMessage()
    # Gmail fills in From with the connected account, the user's own address.
    # A header can't hold a line break; a name scraped off a page sometimes does.
    message["To"] = formataddr((squash_spaces(draft.to_name or ""), draft.to_email))
    message["Subject"] = squash_spaces(draft.subject or "")
    if in_reply_to:
        message["In-Reply-To"] = in_reply_to
        message["References"] = in_reply_to
    # Plain text only: no HTML, so nothing can carry a tracking pixel or a rewritten link.
    message.set_content(draft.body)
    return message


async def _approved(session: AsyncSession, draft: OutreachDraft) -> bool:
    item = await session.scalar(
        select(ReviewItem.id)
        .where(
            ReviewItem.subject_id == draft.id,
            ReviewItem.kind == ReviewKind.OUTREACH,
            ReviewItem.status == ReviewStatus.APPROVED,
        )
        .limit(1)
    )
    return item is not None


async def claimed_today(session: AsyncSession, zone: ZoneInfo, now: datetime) -> int:
    count = await session.scalar(
        select(func.count())
        .select_from(OutreachDraft)
        .where(OutreachDraft.send_claimed_at >= day_start(now, zone))
    )
    return count or 0


async def _attention(
    session: AsyncSession, draft: OutreachDraft | None, reason: str, *, dedupe_key: str | None
) -> None:
    payload = {"draft_id": str(draft.id) if draft else None, "reason": reason}
    await notify(session, NotificationKind.OUTREACH_ATTENTION, payload, dedupe_key=dedupe_key)


async def _cancel(session: AsyncSession, draft: OutreachDraft, reason: str) -> SendOutcome:
    await transition_outreach(session, draft, OutreachStatus.CANCELLED, reason=reason)
    return SendOutcome.CANCELLED


async def _cancel_and_tell(
    session: AsyncSession, draft: OutreachDraft, reason: str, key: str
) -> SendOutcome:
    await _attention(session, draft, reason, dedupe_key=f"outreach-{key}:{draft.id}")
    return await _cancel(session, draft, reason)


async def _reslot(
    session: AsyncSession,
    draft: OutreachDraft,
    *,
    prefs: Preferences,
    now: datetime,
    rng: random.Random,
    reason: str,
) -> SendOutcome:
    try:
        draft.scheduled_for = await _slot(session, draft, prefs, now, rng)
    except NoSlot as exc:
        return await _cancel_and_tell(session, draft, str(exc), "noslot")
    record_event(
        session,
        EntityType.OUTREACH,
        draft.id,
        "rescheduled",
        {"scheduled_for": draft.scheduled_for.isoformat(), "reason": reason},
    )
    return SendOutcome.RESCHEDULED


def _same_address(a: str | None, b: str | None) -> bool:
    return a is not None and b is not None and a.casefold() == b.casefold()


def address_problem(draft: OutreachDraft, contact: Contact) -> str | None:
    if not draft.to_email:
        return f"the draft to {contact.full_name} has no address"
    if not _same_address(contact.email, draft.to_email):
        return f"{contact.full_name}'s address changed from {draft.to_email} after review"
    if contact.email_status is EmailStatus.INVALID:
        return f"{draft.to_email} is marked invalid (it bounced or failed a check)"
    return None


def approval_warnings(draft: OutreachDraft, contact: Contact) -> list[str]:
    warnings = list(draft.violations)
    shaky = (contact.email_confidence or 0.0) < _SHAKY_CONFIDENCE
    if contact.email_status is EmailStatus.UNVERIFIED and shaky:
        warnings.append(f"{draft.to_email} is an unverified guess at the address")
    return warnings


@dataclass(slots=True)
class _PreSend:
    # Follow-ups whose thread (or mailbox search) couldn't be read this run.
    unchecked: set[uuid.UUID] = field(default_factory=set)
    # Follow-ups an answer or bounce outside the thread should stop, with what was found.
    stopped: dict[uuid.UUID, Verdict] = field(default_factory=dict)


async def _claim(
    session: AsyncSession,
    draft: OutreachDraft,
    *,
    prefs: Preferences,
    now: datetime,
    rng: random.Random,
    checks: _PreSend,
) -> _Outgoing | SendOutcome:
    contact = await session.get_one(Contact, draft.contact_id, with_for_update=True)
    if not await _approved(session, draft):
        return await _cancel(session, draft, "it was never approved in review")
    if problem := address_problem(draft, contact):
        return await _cancel_and_tell(session, draft, problem, "unreachable")
    in_reply_to = None
    if draft.follow_up_of_id is not None:
        held = await _hold_follow_up(
            session, draft, contact, prefs=prefs, now=now, rng=rng, checks=checks
        )
        if isinstance(held, SendOutcome):
            return held
        in_reply_to = held
    reason = _off_slot(draft, prefs, now)
    if reason is None and await claimed_today(session, prefs.zone, now) >= (
        prefs.daily_caps.outreach_per_day
    ):
        reason = "daily cap"
    if reason is not None:
        return await _reslot(session, draft, prefs=prefs, now=now, rng=rng, reason=reason)
    try:
        message = build_email(draft, in_reply_to=in_reply_to)
    except ValueError as exc:
        # Cancelled rather than raised, or this draft would stay due and block every one after.
        return await _cancel_and_tell(session, draft, f"the email can't be built: {exc}", "bad")
    draft.send_claimed_at = now
    await transition_outreach(session, draft, OutreachStatus.SENDING)
    return _Outgoing(draft.id, message, draft.gmail_thread_id)


def _off_slot(draft: OutreachDraft, prefs: Preferences, now: datetime) -> str | None:
    if not in_hours(now, zone=prefs.zone, hours=prefs.outreach):
        return "outside working hours"
    if draft.scheduled_for is not None and now - draft.scheduled_for > LATE_AFTER:
        return "missed slot"
    return None


async def _hold_follow_up(
    session: AsyncSession,
    draft: OutreachDraft,
    contact: Contact,
    *,
    prefs: Preferences,
    now: datetime,
    rng: random.Random,
    checks: _PreSend,
) -> SendOutcome | str | None:
    # What stops or delays a follow-up, else the Message-ID it answers.
    assert draft.follow_up_of_id is not None
    original = await session.get_one(OutreachDraft, draft.follow_up_of_id)
    if original.status is not OutreachStatus.SENT:
        return await _cancel(session, draft, f"the first email was {original.status}")
    if (
        contact.replied_at is not None
        and original.sent_at is not None
        and contact.replied_at >= original.sent_at
    ):
        return await _cancel(session, draft, f"{contact.full_name} has replied since")
    if found := checks.stopped.get(draft.id):
        return await _stop_elsewhere(session, draft, contact, found, now)
    checked = original.thread_checked_at is not None and original.thread_checked_at >= now
    if draft.id in checks.unchecked or not checked:
        # A reply could be sitting in a thread nobody could read; never guess there isn't.
        return await _reslot(
            session, draft, prefs=prefs, now=now, rng=rng, reason="replies not checked"
        )
    return original.rfc_message_id


async def _stop_elsewhere(
    session: AsyncSession, draft: OutreachDraft, contact: Contact, found: Verdict, now: datetime
) -> SendOutcome:
    if found == "bounce":
        contact.email_status = EmailStatus.INVALID
        record_event(
            session,
            EntityType.CONTACT,
            contact.id,
            "email_bounced",
            {"email": contact.email, "outside_thread": True},
        )
        reason = f"a delivery failure for {draft.to_email} arrived, so the address is now invalid"
    else:
        contact.replied_at = contact.replied_at or now
        reason = f"{contact.full_name} wrote back outside the thread; check your inbox"
    return await _cancel_and_tell(session, draft, reason, "elsewhere")


def _is_due(now: datetime) -> list[ColumnElement[bool]]:
    return [
        OutreachDraft.channel == OutreachChannel.EMAIL,
        OutreachDraft.status == OutreachStatus.SCHEDULED,
        OutreachDraft.scheduled_for <= now,
    ]


async def _has_due(session: AsyncSession, now: datetime) -> bool:
    return await session.scalar(select(exists().where(*_is_due(now)))) or False


async def _due(session: AsyncSession, now: datetime) -> OutreachDraft | None:
    draft: OutreachDraft | None = await session.scalar(
        select(OutreachDraft)
        .where(*_is_due(now))
        .order_by(OutreachDraft.scheduled_for, OutreachDraft.id)
        .limit(1)
        .with_for_update(skip_locked=True)
    )
    return draft


@dataclass(frozen=True, slots=True)
class _DueFollowUp:
    draft_id: uuid.UUID
    thread_id: str | None
    to_email: str | None
    first_sent_at: datetime | None


async def _due_follow_up_rows(session: AsyncSession, now: datetime) -> list[_DueFollowUp]:
    original = aliased(OutreachDraft)
    rows = await session.execute(
        select(
            OutreachDraft.id,
            OutreachDraft.gmail_thread_id,
            OutreachDraft.to_email,
            original.sent_at,
        )
        .join(original, OutreachDraft.follow_up_of_id == original.id)
        .where(*_is_due(now))
    )
    return [_DueFollowUp(*row) for row in rows]


async def _check_before_follow_ups(
    sessionmaker: async_sessionmaker[AsyncSession], mail: OutreachMail, now: datetime
) -> _PreSend:
    async with sessionmaker() as session:
        due = await _due_follow_up_rows(session, now)
    checks = _PreSend()
    if not due:
        return checks
    # A reply since the last check must still stop the follow-up.
    threads = sorted({d.thread_id for d in due if d.thread_id})
    tracked = await track_replies(sessionmaker, mail, now=now, thread_ids=threads)
    for follow_up in due:
        if follow_up.thread_id is None or follow_up.thread_id in tracked.failed:
            checks.unchecked.add(follow_up.draft_id)
            continue
        try:
            found = await _answered_elsewhere(
                mail, follow_up, tracked.seen.get(follow_up.thread_id, set())
            )
        except Exception:
            log.exception("outreach.search_failed", draft_id=str(follow_up.draft_id))
            checks.unchecked.add(follow_up.draft_id)
            continue
        if found is not None:
            checks.stopped[follow_up.draft_id] = found
    return checks


async def _answered_elsewhere(
    mail: OutreachMail, follow_up: _DueFollowUp, in_thread: set[str]
) -> Verdict | None:
    # Remote servers often send bounces as a new thread, and people reply from scratch. What's
    # in the thread itself (an out-of-office, say) was already judged by the thread check.
    if not follow_up.to_email or follow_up.first_sent_at is None:
        return None
    address = follow_up.to_email.replace('"', "")
    after = int(follow_up.first_sent_at.timestamp())
    daemons = f'from:(mailer-daemon OR postmaster) "{address}" after:{after}'
    if set(await mail.list_message_ids(daemons)) - in_thread:
        return "bounce"
    if set(await mail.list_message_ids(f"from:{address} after:{after}")) - in_thread:
        return "reply"
    return None


async def flag_blocked(
    sessionmaker: async_sessionmaker[AsyncSession],
    *,
    prefs: Preferences,
    now: datetime | None = None,
) -> str | None:
    """Tell the user, once a day, when due emails are stuck behind the Gmail connection."""
    now = now or datetime.now(UTC)
    async with sessionmaker() as session, session.begin():
        blocker = await send_blocker(session)
        if blocker is None or not await _has_due(session, now):
            return blocker
        day = _local_day(now, prefs.zone)
        await _attention(session, None, blocker, dedupe_key=f"outreach-blocked:{day}")
    log.warning("outreach.send_blocked", reason=blocker)
    return blocker


async def send_due_emails(
    sessionmaker: async_sessionmaker[AsyncSession],
    mail: OutreachMail,
    *,
    prefs: Preferences,
    now: datetime | None = None,
    rng: random.Random | None = None,
    limit: int = 20,
) -> SendReport:
    now = now or datetime.now(UTC)
    rng = rng or random.Random()
    report = SendReport()
    async with sessionmaker() as session:
        if not await _has_due(session, now):
            return report
    if blocker := await flag_blocked(sessionmaker, prefs=prefs, now=now):
        report.blocked = blocker
        return report
    checks = await _check_before_follow_ups(sessionmaker, mail, now)

    for _ in range(limit):
        async with sessionmaker() as session, session.begin():
            await _lock_slots(session)
            draft = await _due(session, now)
            if draft is None:
                break
            outgoing = await _claim(session, draft, prefs=prefs, now=now, rng=rng, checks=checks)
        if isinstance(outgoing, SendOutcome):
            report.outcomes[draft.id] = outgoing
            continue
        report.outcomes[draft.id] = await _send(sessionmaker, mail, outgoing, now)
    return report


async def _send(
    sessionmaker: async_sessionmaker[AsyncSession],
    mail: OutreachMail,
    outgoing: _Outgoing,
    now: datetime,
) -> SendOutcome:
    try:
        sent = await mail.send(outgoing.message, thread_id=outgoing.thread_id)
    except asyncio.CancelledError:
        await asyncio.shield(_failed(sessionmaker, outgoing.draft_id, "it was cancelled"))
        raise
    except Exception as exc:
        log.exception("outreach.send_failed", draft_id=str(outgoing.draft_id))
        await _failed(sessionmaker, outgoing.draft_id, f"{type(exc).__name__}: {exc}")
        return SendOutcome.FAILED
    async with sessionmaker() as session, session.begin():
        draft = await session.get_one(OutreachDraft, outgoing.draft_id, with_for_update=True)
        draft.gmail_message_id = sent.id
        draft.gmail_thread_id = sent.thread_id or draft.gmail_thread_id
        record_event(
            session,
            EntityType.OUTREACH,
            draft.id,
            "sent",
            {"gmail_message_id": sent.id, "gmail_thread_id": draft.gmail_thread_id},
        )
        await transition_outreach(session, draft, OutreachStatus.SENT, at=now)
    log.info("outreach.sent", draft_id=str(outgoing.draft_id))
    await _store_message_id(sessionmaker, mail, outgoing.draft_id, sent)
    return SendOutcome.SENT


async def _store_message_id(
    sessionmaker: async_sessionmaker[AsyncSession],
    mail: OutreachMail,
    draft_id: uuid.UUID,
    sent: SentMessage,
) -> None:
    # The follow-up's In-Reply-To needs it, so other mail clients thread it too. The thread
    # check fills it in later if this read fails.
    try:
        thread = await mail.get_thread(sent.thread_id)
    except Exception:
        log.warning("outreach.message_id_unavailable", draft_id=str(draft_id), exc_info=True)
        return
    message_id = next((m.header("Message-ID") for m in thread if m.id == sent.id), "")
    if not message_id:
        return
    async with sessionmaker() as session, session.begin():
        draft = await session.get_one(OutreachDraft, draft_id, with_for_update=True)
        draft.rfc_message_id = draft.rfc_message_id or message_id


async def _failed(
    sessionmaker: async_sessionmaker[AsyncSession], draft_id: uuid.UUID, error: str
) -> None:
    reason = clip(
        f"sending failed partway ({error}); check Gmail's Sent folder before sending it by hand"
    )
    async with sessionmaker() as session, session.begin():
        draft = await session.get_one(OutreachDraft, draft_id, with_for_update=True)
        if draft.status is not OutreachStatus.SENDING:
            return
        draft.failure_reason = reason
        await transition_outreach(session, draft, OutreachStatus.FAILED, reason=reason)
        await _attention(session, draft, reason, dedupe_key=f"outreach-failed:{draft.id}")


async def recover_stuck_sends(
    session: AsyncSession, *, now: datetime | None = None
) -> list[uuid.UUID]:
    # Gmail may have sent them, so a person checks instead of Teky retrying.
    cutoff = (now or datetime.now(UTC)) - _STUCK_AFTER
    stuck = await session.scalars(
        select(OutreachDraft)
        .where(
            OutreachDraft.status == OutreachStatus.SENDING,
            OutreachDraft.send_claimed_at < cutoff,
        )
        .with_for_update(skip_locked=True)
    )
    moved = []
    for draft in list(stuck):
        reason = "the worker stopped mid-send; check Gmail's Sent folder before sending by hand"
        draft.failure_reason = reason
        await transition_outreach(session, draft, OutreachStatus.FAILED, reason=reason)
        await _attention(session, draft, reason, dedupe_key=f"outreach-failed:{draft.id}")
        moved.append(draft.id)
    return moved


# Replies


_DAEMONS = re.compile(r"^(?:mailer-daemon|postmaster|mail-daemon|mailerdaemon)@", re.IGNORECASE)
_AUTO_SUBJECT = re.compile(
    r"\b(?:out of (?:the )?office|automatic reply|auto[- ]?reply|autoreply|auto[- ]?response|"
    r"away from (?:the|my) (?:office|desk)|on vacation|on leave)\b",
    re.IGNORECASE,
)
_BOUNCE_SUBJECT = re.compile(
    r"\b(?:undeliverable|undelivered mail|delivery status notification|"
    r"mail delivery (?:failed|subsystem)|returned mail|delivery (?:has )?failed)\b",
    re.IGNORECASE,
)


def classify_message(message: ThreadMessage, ours: Collection[str]) -> Verdict:
    if message.id in ours or "SENT" in message.labels:
        return "ours"
    sender = parseaddr(message.header("From"))[1]
    content_type = message.header("Content-Type").lower()
    if (
        _DAEMONS.match(sender)
        or message.header("X-Failed-Recipients")
        or ("multipart/report" in content_type and "delivery-status" in content_type)
        or _BOUNCE_SUBJECT.search(message.header("Subject"))
    ):
        return "bounce"
    auto = message.header("Auto-Submitted").strip().lower()
    precedence = message.header("Precedence").strip().lower()
    if (
        (auto and auto != "no")
        or message.header("X-Autoreply")
        or message.header("X-Autorespond")
        or precedence in ("auto_reply", "bulk", "junk", "list")
        or _AUTO_SUBJECT.search(message.header("Subject"))
    ):
        return "auto_reply"
    return "reply"


@dataclass(slots=True)
class TrackReport:
    checked: int = 0
    replied: list[str] = field(default_factory=list)
    bounced: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)
    # Message ids seen in each thread read.
    seen: dict[str, set[str]] = field(default_factory=dict)


async def _threads_to_check(session: AsyncSession, now: datetime) -> list[str]:
    rows = await session.scalars(
        select(OutreachDraft.gmail_thread_id)
        .where(
            OutreachDraft.channel == OutreachChannel.EMAIL,
            OutreachDraft.status == OutreachStatus.SENT,
            OutreachDraft.gmail_thread_id.is_not(None),
            OutreachDraft.sent_at >= now - TRACK_FOR,
            or_(
                OutreachDraft.thread_checked_at.is_(None),
                OutreachDraft.thread_checked_at < now - CHECK_EVERY,
            ),
        )
        .distinct()
    )
    return [thread for thread in rows if thread]


async def track_replies(
    sessionmaker: async_sessionmaker[AsyncSession],
    mail: OutreachMail,
    *,
    now: datetime | None = None,
    thread_ids: Sequence[str] | None = None,
) -> TrackReport:
    now = now or datetime.now(UTC)
    report = TrackReport()
    if thread_ids is None:
        async with sessionmaker() as session:
            thread_ids = await _threads_to_check(session, now)
    for thread_id in thread_ids:
        try:
            messages = await mail.get_thread(thread_id)
        except Exception:
            log.exception("outreach.thread_check_failed", thread_id=thread_id)
            report.failed.append(thread_id)
            continue
        async with sessionmaker() as session, session.begin():
            verdict = await _apply_thread(session, thread_id, messages, now)
        report.checked += 1
        report.seen[thread_id] = {m.id for m in messages}
        if verdict == "reply":
            report.replied.append(thread_id)
        elif verdict == "bounce":
            report.bounced.append(thread_id)
    return report


async def _apply_thread(
    session: AsyncSession, thread_id: str, messages: Sequence[ThreadMessage], now: datetime
) -> Verdict | None:
    drafts = list(
        await session.scalars(
            select(OutreachDraft)
            .where(
                OutreachDraft.gmail_thread_id == thread_id,
                OutreachDraft.channel == OutreachChannel.EMAIL,
            )
            .order_by(OutreachDraft.created_at)
            .with_for_update()
        )
    )
    sent = [d for d in drafts if d.status is OutreachStatus.SENT]
    if not sent:
        return None
    by_id = {m.id: m for m in messages}
    for draft in sent:
        draft.thread_checked_at = now
        if draft.gmail_message_id in by_id and not draft.rfc_message_id:
            draft.rfc_message_id = by_id[draft.gmail_message_id].header("Message-ID") or None

    ours = {d.gmail_message_id for d in drafts if d.gmail_message_id}
    verdicts = [(m, classify_message(m, ours)) for m in messages]
    reply = next((m for m, v in verdicts if v == "reply"), None)
    bounce = next((m for m, v in verdicts if v == "bounce"), None)
    if reply is not None:
        await _replied(session, sent, drafts, reply, now)
        return "reply"
    if bounce is not None:
        await _bounced(session, sent, drafts, bounce, now)
        return "bounce"
    await session.flush()
    return None


async def _cancel_follow_ups(
    session: AsyncSession, drafts: Sequence[OutreachDraft], reason: str
) -> None:
    ids = {d.id for d in drafts}
    pending = await session.scalars(
        select(OutreachDraft)
        .where(OutreachDraft.follow_up_of_id.in_(ids), OutreachDraft.status.in_(UNSENT))
        .with_for_update()
    )
    for follow_up in list(pending):
        await transition_outreach(session, follow_up, OutreachStatus.CANCELLED, reason=reason)


async def _replied(
    session: AsyncSession,
    sent: Sequence[OutreachDraft],
    drafts: Sequence[OutreachDraft],
    reply: ThreadMessage,
    now: datetime,
) -> None:
    at = reply.received_at or now
    contact = await session.get_one(Contact, sent[0].contact_id, with_for_update=True)
    contact.replied_at = at
    sender = reply.header("From")
    for draft in sent:
        draft.replied_at = at
        record_event(
            session, EntityType.OUTREACH, draft.id, "replied", {"gmail_message_id": reply.id}
        )
        await transition_outreach(session, draft, OutreachStatus.REPLIED)
    await _cancel_follow_ups(session, drafts, "the thread got a reply")
    first = sent[0]
    await notify(
        session,
        NotificationKind.OUTREACH_REPLY,
        {
            "draft_id": str(first.id),
            "contact": contact.full_name,
            "from": sender,
            "subject": reply.header("Subject") or first.subject,
            "snippet": reply.snippet[:500],
        },
        dedupe_key=f"outreach-reply:{first.gmail_thread_id}",
    )


async def _bounced(
    session: AsyncSession,
    sent: Sequence[OutreachDraft],
    drafts: Sequence[OutreachDraft],
    bounce: ThreadMessage,
    now: datetime,
) -> None:
    contact = await session.get_one(Contact, sent[0].contact_id, with_for_update=True)
    contact.email_status = EmailStatus.INVALID
    record_event(
        session,
        EntityType.CONTACT,
        contact.id,
        "email_bounced",
        {"email": contact.email, "gmail_message_id": bounce.id},
    )
    for draft in sent:
        draft.bounced_at = bounce.received_at or now
        await transition_outreach(session, draft, OutreachStatus.BOUNCED, reason="it bounced")
    await _cancel_follow_ups(session, drafts, "the first email bounced")
    reason = f"the email to {contact.email} bounced, so the address is now marked invalid"
    await _attention(
        session, sent[0], reason, dedupe_key=f"outreach-bounce:{sent[0].gmail_thread_id}"
    )


# Follow-ups


async def due_follow_ups(
    session: AsyncSession, *, prefs: Preferences, now: datetime | None = None
) -> list[uuid.UUID]:
    # Only threads checked for replies since the follow-up came due count as unanswered.
    now = now or datetime.now(UTC)
    days = prefs.outreach.follow_up_after_business_days
    follow_up = aliased(OutreachDraft)
    rows = await session.execute(
        select(OutreachDraft.id, OutreachDraft.sent_at, OutreachDraft.thread_checked_at)
        .join(Contact, OutreachDraft.contact_id == Contact.id)
        .where(
            OutreachDraft.channel == OutreachChannel.EMAIL,
            OutreachDraft.status == OutreachStatus.SENT,
            OutreachDraft.follow_up_of_id.is_(None),
            OutreachDraft.gmail_thread_id.is_not(None),
            # Business days are never fewer than calendar days, so this only narrows the scan.
            OutreachDraft.sent_at <= now - timedelta(days=days),
            ~exists().where(follow_up.follow_up_of_id == OutreachDraft.id),
            # An answer in another thread (to the email for another application, say) counts.
            or_(Contact.replied_at.is_(None), Contact.replied_at < OutreachDraft.sent_at),
        )
    )
    due = []
    for draft_id, sent_at, checked_at in rows:
        if sent_at is None or checked_at is None:
            continue
        at = add_business_days(sent_at, days, prefs.zone)
        if at <= now and checked_at >= at:
            due.append(draft_id)
    return due


async def draft_follow_up(
    sessionmaker: async_sessionmaker[AsyncSession],
    original_id: uuid.UUID,
    *,
    llm: LLM,
    master: MasterResume,
    settings: Settings,
    prefs: Preferences,
) -> uuid.UUID | None:
    async with sessionmaker() as session:
        original = await session.get_one(OutreachDraft, original_id)
        contact = await session.get_one(Contact, original.contact_id)
        app = (
            await session.get(Application, original.application_id)
            if original.application_id
            else None
        )
        brief = await _brief(
            session,
            contact,
            OutreachKind.FOLLOW_UP_EMAIL,
            app=app,
            master=master,
            settings=settings,
            earlier=Earlier(original.subject, original.body),
        )
    # The LLM call runs with no transaction open.
    result = await write_outreach(
        llm,
        master,
        brief,
        model=settings.llm_model_smart,
        note_chars=prefs.outreach.connection_note_chars,
    )
    async with sessionmaker() as session, session.begin():
        original = await session.get_one(OutreachDraft, original_id, with_for_update=True)
        if original.status is not OutreachStatus.SENT:
            return None
        follow_up_id: uuid.UUID | None = await session.scalar(
            insert(OutreachDraft)
            .values(
                contact_id=original.contact_id,
                application_id=original.application_id,
                channel=OutreachChannel.EMAIL,
                kind=OutreachKind.FOLLOW_UP_EMAIL,
                status=OutreachStatus.DRAFT,
                body=result.body,
                to_email=original.to_email,
                to_name=original.to_name,
                follow_up_of_id=original.id,
                gmail_thread_id=original.gmail_thread_id,
            )
            .on_conflict_do_nothing(index_elements=[OutreachDraft.follow_up_of_id])
            .returning(OutreachDraft.id)
        )
        if follow_up_id is None:
            return None
        draft = await session.get_one(OutreachDraft, follow_up_id)
        await _store(session, draft, result)
    return follow_up_id


async def draft_due_follow_ups(
    sessionmaker: async_sessionmaker[AsyncSession],
    *,
    llm: LLM,
    master: MasterResume,
    settings: Settings,
    prefs: Preferences,
    now: datetime | None = None,
) -> list[uuid.UUID]:
    async with sessionmaker() as session:
        due = await due_follow_ups(session, prefs=prefs, now=now)
    drafted = []
    for original_id in due:
        try:
            follow_up = await draft_follow_up(
                sessionmaker, original_id, llm=llm, master=master, settings=settings, prefs=prefs
            )
        except Exception:
            log.exception("outreach.follow_up_failed", draft_id=str(original_id))
            continue
        if follow_up is not None:
            drafted.append(follow_up)
    return drafted


# Check-ins


async def due_check_ins(
    session: AsyncSession, *, prefs: Preferences, now: datetime | None = None
) -> list[uuid.UUID]:
    today = _local_day(now or datetime.now(UTC), prefs.zone)
    rows = await session.scalars(
        select(Contact.id).where(
            Contact.check_in_on <= today,
            Contact.email.is_not(None),
            Contact.email_status != EmailStatus.INVALID,
        )
    )
    return list(rows)


async def _check_in_application(session: AsyncSession, contact: Contact) -> Application | None:
    """The application their "get back in touch" email was about, for the role and the resume
    facts. The newest one at the company could be another role entirely, so none at all when
    the email named none Teky could tell."""
    about = or_(
        Event.payload["contact_id"].astext == str(contact.id),
        # Recorded before the contact was kept on the event.
        and_(
            Event.payload["contact_id"].astext.is_(None),
            func.lower(Event.payload["sender"].astext) == func.lower(contact.email),
        ),
    )
    return await session.scalar(
        select(Application)
        .join(Event, Event.entity_id == Application.id)
        .join(Job, Job.id == Application.job_id)
        .where(
            Event.entity_type == EntityType.APPLICATION,
            Event.kind == "later_from_email",
            Job.company_id == contact.company_id,
            about,
        )
        .order_by(Event.created_at.desc(), Event.id.desc())
        .limit(1)
    )


async def draft_check_in(
    sessionmaker: async_sessionmaker[AsyncSession],
    contact_id: uuid.UUID,
    *,
    llm: LLM,
    master: MasterResume,
    settings: Settings,
    prefs: Preferences,
) -> uuid.UUID | None:
    kind = OutreachKind.CHECK_IN_EMAIL
    async with sessionmaker() as session:
        contact = await session.get_one(Contact, contact_id)
        due_on = contact.check_in_on
        if due_on is None:
            return None
        _check_reachable(contact, kind)
        app = await _check_in_application(session, contact)
        brief = await _brief(
            session,
            contact,
            kind,
            app=app,
            master=master,
            settings=settings,
            earlier=Earlier(None, contact.check_in_note) if contact.check_in_note else None,
        )
    result = await write_outreach(
        llm,
        master,
        brief,
        model=settings.llm_model_smart,
        note_chars=prefs.outreach.connection_note_chars,
    )
    async with sessionmaker() as session, session.begin():
        contact = await session.get_one(Contact, contact_id, with_for_update=True)
        # Moved or cleared while the model was writing.
        if contact.check_in_on != due_on:
            return None
        _check_reachable(contact, kind)
        contact.check_in_on = None
        draft = OutreachDraft(
            contact_id=contact.id,
            application_id=app.id if app is not None else None,
            channel=channel_for(kind),
            kind=kind,
        )
        _address(draft, contact)
        draft = await _store(session, draft, result)
        company = await session.get_one(Company, contact.company_id)
        reason = (
            f"it's time to get back in touch with {contact.full_name} at {company.name}, as they "
            "asked; the email is drafted and waiting for your review"
        )
        await _attention(session, draft, reason, dedupe_key=f"check-in:{contact.id}:{due_on}")
        return draft.id


async def draft_due_check_ins(
    sessionmaker: async_sessionmaker[AsyncSession],
    *,
    llm: LLM,
    master: MasterResume,
    settings: Settings,
    prefs: Preferences,
    now: datetime | None = None,
) -> list[uuid.UUID]:
    async with sessionmaker() as session:
        due = await due_check_ins(session, prefs=prefs, now=now)
    drafted = []
    for contact_id in due:
        try:
            draft_id = await draft_check_in(
                sessionmaker, contact_id, llm=llm, master=master, settings=settings, prefs=prefs
            )
        except CannotDraft as exc:
            log.info("outreach.check_in_skipped", contact_id=str(contact_id), reason=str(exc))
            continue
        except Exception:
            log.exception("outreach.check_in_failed", contact_id=str(contact_id))
            continue
        if draft_id is not None:
            drafted.append(draft_id)
    return drafted
