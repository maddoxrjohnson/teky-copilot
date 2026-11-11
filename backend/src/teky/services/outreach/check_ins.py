import uuid
from datetime import UTC, datetime

import structlog
from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from teky.config import Settings
from teky.db.models import Application, Company, Contact, Event, Job
from teky.domain.enums import EmailStatus, EntityType
from teky.domain.outreach import OutreachKind
from teky.llm.base import LLM
from teky.network.drafting import Earlier
from teky.preferences import Preferences
from teky.resume.models import MasterResume
from teky.services.outreach.base import CannotDraft, _attention, _local_day
from teky.services.outreach.drafting import _brief, _check_reachable, _new_draft, _store, _write

log = structlog.get_logger()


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
