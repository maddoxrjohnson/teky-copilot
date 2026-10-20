import uuid
from datetime import datetime
from typing import Any

from teky.api.schemas.common import ORMModel
from teky.api.schemas.companies import CompanyOut
from teky.domain.enums import AtsProvider, JobSource, Workplace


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
    created_at: datetime
    platforms: list[JobSource]


class JobSourceOut(ORMModel):
    source: JobSource
    external_id: str
    url: str
    seen_at: datetime
    raw: dict[str, Any]


class JobDetail(JobOut):
    description: str | None
    company: CompanyOut
    sources: list[JobSourceOut]
