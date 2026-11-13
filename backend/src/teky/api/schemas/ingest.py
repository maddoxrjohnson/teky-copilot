import uuid
from datetime import datetime
from typing import Any

from pydantic import BaseModel, model_validator

from teky.db.models import Event
from teky.services.ingestion import IngestionCounts, RunStatus


class IngestQueued(BaseModel):
    # False when a manual run was already queued or running.
    queued: bool


class IngestRunOut(BaseModel):
    run_id: uuid.UUID
    status: RunStatus
    started_at: datetime
    finished_at: datetime | None
    counts: IngestionCounts
    errors: list[str]
    # False when alert emails were switched off. Runs from before the switch all read them.
    alert_emails: bool = True

    @model_validator(mode="before")
    @classmethod
    def _from_event(cls, value: Any) -> Any:
        if isinstance(value, Event):
            return {"run_id": value.entity_id, **value.payload}
        return value
