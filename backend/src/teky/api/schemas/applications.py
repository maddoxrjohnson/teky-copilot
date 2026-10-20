import uuid
from datetime import datetime
from typing import Any

from pydantic import BaseModel

from teky.api.schemas.common import ORMModel
from teky.domain.applications import ApplicationStatus
from teky.domain.enums import ApplicationChannel


class ApplicationOut(ORMModel):
    id: uuid.UUID
    job_id: uuid.UUID
    status: ApplicationStatus
    channel: ApplicationChannel
    resume_version_id: uuid.UUID | None
    answers: dict[str, Any]
    failure_reason: str | None
    submitted_at: datetime | None
    created_at: datetime
    updated_at: datetime


class ApplicationCreate(BaseModel):
    job_id: uuid.UUID
    channel: ApplicationChannel = ApplicationChannel.ATS


class TailorQueued(BaseModel):
    application_id: uuid.UUID
    # False when a tailor job for the application was already queued or running.
    queued: bool
