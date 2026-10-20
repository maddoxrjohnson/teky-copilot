import uuid

from fastapi import APIRouter
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from teky.api.deps import SessionDep
from teky.api.errors import NotFound
from teky.api.pagination import Limit, Offset, paginate
from teky.api.schemas.common import Page
from teky.api.schemas.outreach import OutreachDraftOut
from teky.db.models import Contact, OutreachDraft
from teky.domain.outreach import OutreachStatus

router = APIRouter(prefix="/outreach-drafts", tags=["outreach"])

_WITH_RECIPIENT = selectinload(OutreachDraft.contact).selectinload(Contact.company)


@router.get("")
async def list_outreach_drafts(
    session: SessionDep,
    status: OutreachStatus | None = None,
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
    return await paginate(session, stmt, OutreachDraftOut, limit, offset)


@router.get("/{draft_id}")
async def get_outreach_draft(session: SessionDep, draft_id: uuid.UUID) -> OutreachDraftOut:
    draft = await session.scalar(
        select(OutreachDraft).where(OutreachDraft.id == draft_id).options(_WITH_RECIPIENT)
    )
    if draft is None:
        raise NotFound("OutreachDraft", draft_id)
    return OutreachDraftOut.model_validate(draft)
