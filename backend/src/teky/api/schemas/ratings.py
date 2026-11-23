import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

from teky.api.schemas.common import ORMModel
from teky.api.schemas.jobs import JobOut
from teky.domain.enums import RatingSource, RatingVerdict


class RatingIn(BaseModel):
    verdict: RatingVerdict
    reason: str | None = Field(None, max_length=1000)


class RatingOut(ORMModel):
    job_id: uuid.UUID
    verdict: RatingVerdict
    reason: str | None
    source: RatingSource
    rated_at: datetime


class RateJob(JobOut):
    company_name: str
    description_excerpt: str | None
    reasons: list[str]
    red_flags: list[str]


class NextToRate(BaseModel):
    job: RateJob | None
    band: Literal["high", "middle", "low"] | None
    rated: int
    target: int
