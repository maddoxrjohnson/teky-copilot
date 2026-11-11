import asyncio
import random
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage
from email.utils import formataddr
from enum import StrEnum
from zoneinfo import ZoneInfo

import structlog
from sqlalchemy import ColumnElement, exists, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import aliased

from teky.db.models import Contact, OutreachDraft, ReviewItem
from teky.domain.clock import day_start
from teky.domain.enums import EmailStatus, EntityType, OutreachChannel, ReviewKind, ReviewStatus
from teky.domain.outreach import OutreachStatus
from teky.ingest.gmail import SentMessage
from teky.network.schedule import NoSlot, in_hours
from teky.preferences import Preferences
from teky.resume.verify import squash_spaces
from teky.services.events import record_event
from teky.services.outreach.base import OutreachMail, Verdict, _attention, _local_day, send_blocker
from teky.services.outreach.replies import track_replies
from teky.services.outreach.review import address_problem
from teky.services.outreach.scheduling import _lock_slots, _slot
from teky.services.workflow import clip, transition_outreach

log = structlog.get_logger()

_STUCK_AFTER = timedelta(minutes=15)
# A send this far past its slot (the worker was down, or Gmail was disconnected) gets a new
# slot instead of going out in a burst with everything else that piled up.
LATE_AFTER = timedelta(minutes=15)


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


async def _mark_failed(session: AsyncSession, draft: OutreachDraft, reason: str) -> None:
    draft.failure_reason = reason
    await transition_outreach(session, draft, OutreachStatus.FAILED, reason=reason)
    await _attention(session, draft, reason, dedupe_key=f"outreach-failed:{draft.id}")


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
        await _mark_failed(session, draft, reason)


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
        await _mark_failed(session, draft, reason)
        moved.append(draft.id)
    return moved
