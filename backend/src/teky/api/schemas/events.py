import uuid
from datetime import datetime
from typing import Any

from teky.api.schemas.common import ORMModel
from teky.domain.enums import EntityType


class EventOut(ORMModel):
    id: int
    entity_type: EntityType
    entity_id: uuid.UUID
    kind: str
    payload: dict[str, Any]
    created_at: datetime
