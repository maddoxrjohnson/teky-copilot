import uuid
from datetime import UTC, datetime, timedelta

import httpx
import structlog
from sqlalchemy import or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from teky.config import Settings
from teky.db.models import Application, Contact, Job, OutreachDraft
from teky.domain.applications import ApplicationStatus
from teky.domain.enums import ContactKind, EmailStatus
from teky.domain.outreach import OutreachKind, OutreachStatus
from teky.llm.base import LLM
from teky.network.brave import BraveBudget
from teky.network.email import MxCheck, dns_mx_check
from teky.network.roles import Tier
from teky.preferences import Preferences
from teky.resume.models import MasterResume
from teky.services.contacts import candidate_school, discover_contacts
from teky.services.outreach import draft_outside_transaction

log = structlog.get_logger()

SUGGESTED_CONTACTS = 2
_READY = (ApplicationStatus.APPROVED, ApplicationStatus.SUBMITTED)
# Anything that got there longer ago predates the toggle being on; it isn't worth a surprise
# batch of drafts.
_RECENT = timedelta(days=3)
_EMAIL_KINDS = {
    ContactKind.RECRUITER: OutreachKind.RECRUITER_EMAIL,
    ContactKind.HIRING_MANAGER: OutreachKind.HIRING_MANAGER_EMAIL,
    ContactKind.ENGINEER: OutreachKind.HIRING_MANAGER_EMAIL,
    ContactKind.ALUMNI: OutreachKind.ALUMNI_EMAIL,
}


async def due_for_suggestions(
    session: AsyncSession, *, now: datetime | None = None
) -> list[uuid.UUID]:
    since = (now or datetime.now(UTC)) - _RECENT
    rows = await session.scalars(
        select(Application.id).where(
            Application.status.in_(_READY),
            Application.outreach_suggested_at.is_(None),
            Application.updated_at >= since,
            # One recorded from an old confirmation email is new to Teky, not to the company.
            or_(Application.submitted_at.is_(None), Application.submitted_at >= since),
        )
    )
    return list(rows)


async def mark_suggested(session: AsyncSession, application_id: uuid.UUID) -> bool:
    marked = await session.scalar(
        update(Application)
        .where(Application.id == application_id, Application.outreach_suggested_at.is_(None))
        .values(outreach_suggested_at=datetime.now(UTC))
        .returning(Application.id)
    )
    return marked is not None


def suggested_kind(contact: Contact) -> OutreachKind | None:
    emailable = contact.email and contact.email_status is not EmailStatus.INVALID
    if emailable and (kind := _EMAIL_KINDS.get(contact.kind)):
        return kind
    if contact.linkedin_url:
        return OutreachKind.LINKEDIN_CONNECTION_NOTE
    return None


async def pick_contacts(
    session: AsyncSession, ranked: list[tuple[Contact, Tier]]
) -> list[tuple[Contact, OutreachKind]]:
    written = set(
        await session.scalars(
            select(OutreachDraft.contact_id).where(
                OutreachDraft.contact_id.in_([c.id for c, _ in ranked]),
                OutreachDraft.status.not_in((OutreachStatus.REJECTED, OutreachStatus.CANCELLED)),
            )
        )
    )
    picks = []
    for contact, _ in ranked:
        kind = suggested_kind(contact)
        if kind is None or contact.id in written or contact.replied_at is not None:
            continue
        picks.append((contact, kind))
        if len(picks) == SUGGESTED_CONTACTS:
            break
    return picks


async def suggest_outreach(
    sessionmaker: async_sessionmaker[AsyncSession],
    application_id: uuid.UUID,
    *,
    http: httpx.AsyncClient,
    llm: LLM,
    master: MasterResume,
    settings: Settings,
    prefs: Preferences,
    mx_check: MxCheck = dns_mx_check,
    budget: BraveBudget | None = None,
) -> list[uuid.UUID]:
    async with sessionmaker() as session:
        app = await session.get(Application, application_id)
        if app is None:
            return []
        job = await session.get_one(Job, app.job_id)
    ranked = await discover_contacts(
        sessionmaker,
        job.company_id,
        application_id,
        http=http,
        llm=llm,
        settings=settings,
        school=candidate_school(settings, master),
        mx_check=mx_check,
        budget=budget,
    )
    async with sessionmaker() as session:
        picks = [(c.id, kind) for c, kind in await pick_contacts(session, ranked)]

    drafted = []
    for contact_id, kind in picks:
        # One draft at a time, so a model failure on the second keeps the first.
        try:
            draft_id = await draft_outside_transaction(
                sessionmaker,
                application_id,
                contact_id,
                kind,
                llm=llm,
                master=master,
                settings=settings,
                note_chars=prefs.outreach.connection_note_chars,
                event=("suggested", {"application_id": str(application_id), "kind": kind}),
            )
        except Exception:
            log.exception(
                "outreach.suggestion_failed",
                application_id=str(application_id),
                contact_id=str(contact_id),
            )
            continue
        drafted.append(draft_id)
    log.info("outreach.suggested", application_id=str(application_id), drafts=len(drafted))
    return drafted
