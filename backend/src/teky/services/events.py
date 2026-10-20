import uuid
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from teky.db.models import Event
from teky.domain.enums import EntityType


def record_event(
    session: AsyncSession,
    entity_type: EntityType,
    entity_id: uuid.UUID,
    kind: str,
    payload: dict[str, Any] | None = None,
) -> Event:
    event = Event(entity_type=entity_type, entity_id=entity_id, kind=kind, payload=payload or {})
    session.add(event)
    return event
