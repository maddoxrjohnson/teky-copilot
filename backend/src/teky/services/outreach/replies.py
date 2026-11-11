import re
from collections.abc import Collection, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from email.utils import parseaddr

import structlog
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from teky.db.models import Contact, OutreachDraft
from teky.domain.enums import EmailStatus, EntityType, NotificationKind, OutreachChannel
from teky.domain.outreach import UNSENT, OutreachStatus
from teky.ingest.gmail import ThreadMessage
from teky.services.events import record_event
from teky.services.notifications import notify
from teky.services.outreach.base import OutreachMail, Verdict, _attention
from teky.services.workflow import transition_outreach

log = structlog.get_logger()

CHECK_EVERY = timedelta(minutes=30)
# A thread with no answer by then won't get one worth tracking.
TRACK_FOR = timedelta(days=45)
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
