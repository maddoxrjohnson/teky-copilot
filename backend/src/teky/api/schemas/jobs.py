import uuid
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

from teky.api.schemas.common import ORMModel
from teky.api.schemas.companies import CompanyOut
from teky.domain.applications import ApplicationOutcome, ApplicationStatus
from teky.domain.enums import (
    ApplicationChannel,
    AtsProvider,
    DescriptionSource,
    JobSource,
    Workplace,
)
from teky.domain.jobs import DESCRIPTION_MAX_CHARS, DESCRIPTION_MIN_CHARS


class JobOut(ORMModel):
    id: uuid.UUID
    company_id: uuid.UUID
    title: str
    location: str | None
    workplace: Workplace
    apply_url: str
    ats_provider: AtsProvider | None
    ats_job_id: str | None
    posted_at: datetime | None
    closed_at: datetime | None
    fit_score: float | None
    # Scored from the title, company and location alone; it can't make an application yet.
    fit_provisional: bool
    has_description: bool
    description_source: DescriptionSource | None
    created_at: datetime
    platforms: list[JobSource]


class JobSourceOut(ORMModel):
    source: JobSource
    external_id: str
    url: str
    seen_at: datetime
    raw: dict[str, Any]


class RoleApplication(ORMModel):
    id: uuid.UUID
    job_id: uuid.UUID
    status: ApplicationStatus
    channel: ApplicationChannel
    outcome: ApplicationOutcome
    submitted_at: datetime | None
    applied_at: datetime | None
    created_at: datetime


class JobDetail(JobOut):
    description: str | None
    company: CompanyOut
    sources: list[JobSourceOut]
    # Every application to this role, on this posting or an earlier one, newest first. Applying
    # again is always allowed, short of one still on its way for this posting.
    previous_applications: list[RoleApplication] = Field(default_factory=list)


class DescriptionIn(BaseModel):
    # Untrusted text from a job board; it only ever reaches a model fenced as untrusted.
    text: str = Field(min_length=DESCRIPTION_MIN_CHARS, max_length=DESCRIPTION_MAX_CHARS)
    source: Literal["pasted", "extension"] = "pasted"


class RecheckQueued(BaseModel):
    jobs: int
    companies: int
    # False when an ingest run was already queued or running; it picks the jobs up all the same.
    queued: bool


class RescoreQueued(BaseModel):
    jobs: int
    queued: bool
