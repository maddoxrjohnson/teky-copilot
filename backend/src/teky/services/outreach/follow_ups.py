import uuid
from datetime import UTC, datetime, timedelta

import structlog
from sqlalchemy import exists, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import aliased

from teky.config import Settings
from teky.db.models import Application, Contact, OutreachDraft
from teky.domain.enums import OutreachChannel
from teky.domain.outreach import OutreachKind, OutreachStatus
from teky.llm.base import LLM
from teky.network.drafting import Earlier
from teky.network.schedule import add_business_days
from teky.preferences import Preferences
from teky.resume.models import MasterResume
from teky.services.outreach.drafting import _brief, _store, _write

log = structlog.get_logger()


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
