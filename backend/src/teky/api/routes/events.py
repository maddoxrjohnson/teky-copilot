import uuid

from fastapi import APIRouter
from sqlalchemy import select

from teky.api.deps import SessionDep
from teky.api.pagination import Limit, Offset, paginate
from teky.api.schemas.common import Page
from teky.api.schemas.events import EventOut
from teky.db.models import Event
from teky.domain.enums import EntityType

router = APIRouter(prefix="/events", tags=["events"])


@router.get("")
async def list_events(
    session: SessionDep,
    *,
    entity_id: uuid.UUID | None = None,
    entity_type: EntityType | None = None,
    kind: str | None = None,
    newest_first: bool = False,
    limit: Limit = 100,
    offset: Offset = 0,
) -> Page[EventOut]:
    stmt = select(Event).order_by(Event.id.desc() if newest_first else Event.id)
    if kind is not None:
        stmt = stmt.where(Event.kind == kind)
    if entity_id is not None:
        stmt = stmt.where(Event.entity_id == entity_id)
    if entity_type is not None:
        stmt = stmt.where(Event.entity_type == entity_type)
    return await paginate(session, stmt, EventOut, limit, offset)
