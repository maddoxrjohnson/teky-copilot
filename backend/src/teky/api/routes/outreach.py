import uuid

from fastapi import APIRouter, HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from teky.api.deps import LLMDep, SessionDep, SettingsDep
from teky.api.errors import NotFound, get_or_404
from teky.api.pagination import Limit, Offset, paginate
from teky.api.schemas.common import Page
from teky.api.schemas.outreach import (
    FollowUpOut,
    OutreachDraftCreate,
    OutreachDraftOut,
    OutreachDraftPatch,
    ThreadStatusOut,
)
from teky.config import Settings
from teky.db.models import Application, Contact, OutreachDraft
from teky.domain.enums import OutreachChannel
from teky.domain.outreach import OutreachStatus
from teky.preferences import Preferences, PreferencesMissing, load_preferences
from teky.resume.models import MasterResume, load_master
from teky.services.outreach import draft_for_application, edit_draft, send_blocker

router = APIRouter(tags=["outreach"])

_WITH_RECIPIENT = selectinload(OutreachDraft.contact).selectinload(Contact.company)


def _master(settings: Settings) -> MasterResume:
    if not settings.resume_path.is_file():
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no master resume; see resume/example.yaml")
    return load_master(settings.resume_path)


def _prefs(settings: Settings) -> Preferences:
    # Drafting only needs the note length, which has a sensible default.
    try:
        return load_preferences(settings.preferences_path)
    except PreferencesMissing:
        return Preferences(titles=["any"])


async def _out(session: AsyncSession, draft_id: uuid.UUID) -> OutreachDraftOut:
    draft = await session.scalar(
        select(OutreachDraft)
        .where(OutreachDraft.id == draft_id)
        .options(_WITH_RECIPIENT)
        .execution_options(populate_existing=True)
    )
    if draft is None:
        raise NotFound("OutreachDraft", draft_id)
    return OutreachDraftOut.model_validate(draft)


@router.post("/applications/{application_id}/outreach/draft", status_code=status.HTTP_201_CREATED)
async def draft_outreach(
    session: SessionDep,
    settings: SettingsDep,
    llm: LLMDep,
    application_id: uuid.UUID,
    body: OutreachDraftCreate,
) -> OutreachDraftOut:
    """Write a message to one of the company's contacts; it goes to review before anything is
    sent."""
    app = await get_or_404(session, Application, application_id)
    contact = await get_or_404(session, Contact, body.contact_id)
    draft = await draft_for_application(
        session,
        app,
        contact,
        body.kind,
        llm=llm,
        master=_master(settings),
        settings=settings,
        prefs=_prefs(settings),
    )
    return await _out(session, draft.id)


@router.get("/outreach-drafts")
async def list_outreach_drafts(
    session: SessionDep,
    status: OutreachStatus | None = None,
    application_id: uuid.UUID | None = None,
    limit: Limit = 50,
    offset: Offset = 0,
) -> Page[OutreachDraftOut]:
    stmt = (
        select(OutreachDraft)
        .options(_WITH_RECIPIENT)
        .order_by(OutreachDraft.updated_at.desc(), OutreachDraft.id)
    )
    if status is not None:
        stmt = stmt.where(OutreachDraft.status == status)
    if application_id is not None:
        stmt = stmt.where(OutreachDraft.application_id == application_id)
    return await paginate(session, stmt, OutreachDraftOut, limit, offset)


@router.get("/outreach-drafts/{draft_id}")
async def get_outreach_draft(session: SessionDep, draft_id: uuid.UUID) -> OutreachDraftOut:
    return await _out(session, draft_id)


@router.patch("/outreach-drafts/{draft_id}")
async def patch_outreach_draft(
    session: SessionDep, settings: SettingsDep, draft_id: uuid.UUID, body: OutreachDraftPatch
) -> OutreachDraftOut:
    """Edit the subject or body while the draft waits for review; the check runs again."""
    draft = await get_or_404(session, OutreachDraft, draft_id)
    await edit_draft(
        session,
        draft,
        subject=body.subject,
        body=body.body,
        master=_master(settings),
        settings=settings,
        prefs=_prefs(settings),
    )
    return await _out(session, draft.id)


@router.get("/outreach-drafts/{draft_id}/thread")
async def get_outreach_thread(session: SessionDep, draft_id: uuid.UUID) -> ThreadStatusOut:
    draft = await get_or_404(session, OutreachDraft, draft_id)
    follow_up = await session.scalar(
        select(OutreachDraft).where(OutreachDraft.follow_up_of_id == draft.id)
    )
    blocker = await send_blocker(session) if draft.channel is OutreachChannel.EMAIL else None
    return ThreadStatusOut(
        draft_id=draft.id,
        status=draft.status,
        gmail_thread_id=draft.gmail_thread_id,
        sent_at=draft.sent_at,
        replied_at=draft.replied_at,
        bounced_at=draft.bounced_at,
        thread_checked_at=draft.thread_checked_at,
        follow_up=FollowUpOut.model_validate(follow_up) if follow_up else None,
        send_blocker=blocker,
    )
