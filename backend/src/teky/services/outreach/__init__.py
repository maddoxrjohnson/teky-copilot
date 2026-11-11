import uuid
from datetime import UTC, datetime, timedelta

import structlog
from sqlalchemy import and_, exists, func, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import aliased

from teky.config import Settings
from teky.db.models import Application, Company, Contact, Event, Job, OutreachDraft
from teky.domain.enums import EmailStatus, EntityType, OutreachChannel
from teky.domain.outreach import OutreachKind, OutreachStatus
from teky.llm.base import LLM
from teky.network.drafting import Earlier
from teky.network.schedule import add_business_days
from teky.preferences import Preferences
from teky.resume.models import MasterResume
from teky.services.outreach.base import (
    EDITABLE,
    CannotDraft,
    DraftLocked,
    GmailSendBlocked,
    OutreachError,
    OutreachMail,
    UnacknowledgedWarnings,
    Verdict,
    _attention,
    _local_day,
    send_blocker,
)
from teky.services.outreach.drafting import (
    _brief,
    _check_reachable,
    _new_draft,
    _store,
    _write,
    draft_outside_transaction,
    edit_draft,
)
from teky.services.outreach.replies import (
    CHECK_EVERY,
    TRACK_FOR,
    TrackReport,
    classify_message,
    track_replies,
)
from teky.services.outreach.review import address_problem, approval_warnings
from teky.services.outreach.scheduling import schedule_approved, schedule_email
from teky.services.outreach.sending import (
    LATE_AFTER,
    SendOutcome,
    SendReport,
    build_email,
    claimed_today,
    flag_blocked,
    recover_stuck_sends,
    send_due_emails,
)

__all__ = [
    "CHECK_EVERY",
    "EDITABLE",
    "LATE_AFTER",
    "TRACK_FOR",
    "CannotDraft",
    "DraftLocked",
    "GmailSendBlocked",
    "OutreachError",
    "OutreachMail",
    "SendOutcome",
    "SendReport",
    "TrackReport",
    "UnacknowledgedWarnings",
    "Verdict",
    "address_problem",
    "approval_warnings",
    "build_email",
    "claimed_today",
    "classify_message",
    "draft_check_in",
    "draft_due_check_ins",
    "draft_due_follow_ups",
    "draft_follow_up",
    "draft_outside_transaction",
    "due_check_ins",
    "due_follow_ups",
    "edit_draft",
    "flag_blocked",
    "recover_stuck_sends",
    "schedule_approved",
    "schedule_email",
    "send_blocker",
    "send_due_emails",
    "track_replies",
]


log = structlog.get_logger()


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
    result = await _write(llm, master, brief, settings, prefs.outreach.connection_note_chars)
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
    result = await _write(llm, master, brief, settings, prefs.outreach.connection_note_chars)
    async with sessionmaker() as session, session.begin():
        contact = await session.get_one(Contact, contact_id, with_for_update=True)
        # Moved or cleared while the model was writing.
        if contact.check_in_on != due_on:
            return None
        _check_reachable(contact, kind)
        contact.check_in_on = None
        draft = await _store(
            session, _new_draft(app.id if app is not None else None, contact, kind), result
        )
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
