import uuid
from datetime import datetime

from pydantic import BaseModel

from teky.api.schemas.common import ORMModel
from teky.domain.enums import ReviewKind, ReviewStatus


class ReviewItemOut(ORMModel):
    id: uuid.UUID
    kind: ReviewKind
    status: ReviewStatus
    subject_id: uuid.UUID
    reason: str | None
    notes: str | None
    created_at: datetime
    resolved_at: datetime | None


class ReviewDecision(BaseModel):
    notes: str | None = None
