import uuid

from fastapi import APIRouter
from sqlalchemy import select

from teky.api.deps import SessionDep
from teky.api.errors import get_or_404
from teky.api.pagination import Limit, Offset, paginate
from teky.api.schemas.common import Page
from teky.api.schemas.reviews import ReviewDecision, ReviewItemOut
from teky.db.models import ReviewItem
from teky.domain.enums import ReviewStatus
from teky.services.workflow import resolve_review

router = APIRouter(prefix="/review-items", tags=["review-items"])


@router.get("")
async def list_review_items(
    session: SessionDep,
    status: ReviewStatus = ReviewStatus.PENDING,
    limit: Limit = 50,
    offset: Offset = 0,
) -> Page[ReviewItemOut]:
    stmt = (
        select(ReviewItem)
        .where(ReviewItem.status == status)
        .order_by(ReviewItem.created_at, ReviewItem.id)
    )
    return await paginate(session, stmt, ReviewItemOut, limit, offset)


async def _decide(
    session: SessionDep, item_id: uuid.UUID, decision: ReviewStatus, body: ReviewDecision | None
) -> ReviewItemOut:
    item = await get_or_404(session, ReviewItem, item_id)
    notes = body.notes if body else None
    return ReviewItemOut.model_validate(await resolve_review(session, item, decision, notes=notes))


@router.post("/{item_id}/approve")
async def approve(
    session: SessionDep, item_id: uuid.UUID, body: ReviewDecision | None = None
) -> ReviewItemOut:
    return await _decide(session, item_id, ReviewStatus.APPROVED, body)


@router.post("/{item_id}/reject")
async def reject(
    session: SessionDep, item_id: uuid.UUID, body: ReviewDecision | None = None
) -> ReviewItemOut:
    return await _decide(session, item_id, ReviewStatus.REJECTED, body)
