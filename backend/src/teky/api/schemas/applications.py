import uuid
from datetime import datetime
from typing import Any

from pydantic import AliasPath, BaseModel, Field

from teky.api.schemas.common import ErrorBody, ORMModel
from teky.domain.applications import ApplicationStatus
from teky.domain.enums import ApplicationChannel


class JobSummary(ORMModel):
    id: uuid.UUID
    title: str
    company_name: str = Field(validation_alias=AliasPath("company", "name"))
    apply_url: str
    fit_score: float | None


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
    job: JobSummary


class ApplicationCreate(BaseModel):
    job_id: uuid.UUID
    channel: ApplicationChannel = ApplicationChannel.ATS


class TailorQueued(BaseModel):
    application_id: uuid.UUID
    # False when a tailor job for the application was already queued or running.
    queued: bool


class ApplicationExists(ErrorBody):
    # Absent if the application was deleted between the insert and the lookup of its id.
    application_id: uuid.UUID | None = None
