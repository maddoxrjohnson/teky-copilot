from fastapi import APIRouter
from sqlalchemy import select

from teky.api.deps import SessionDep
from teky.api.pagination import Limit, Offset, paginate
from teky.api.schemas.common import Page
from teky.api.schemas.outreach import OutreachDraftOut
from teky.db.models import OutreachDraft
from teky.domain.outreach import OutreachStatus

router = APIRouter(prefix="/outreach-drafts", tags=["outreach"])


@router.get("")
async def list_outreach_drafts(
    session: SessionDep,
    status: OutreachStatus | None = None,
    limit: Limit = 50,
    offset: Offset = 0,
) -> Page[OutreachDraftOut]:
    stmt = select(OutreachDraft).order_by(OutreachDraft.updated_at.desc(), OutreachDraft.id)
    if status is not None:
        stmt = stmt.where(OutreachDraft.status == status)
    return await paginate(session, stmt, OutreachDraftOut, limit, offset)
