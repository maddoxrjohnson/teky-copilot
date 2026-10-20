import uuid
from datetime import datetime

from teky.api.schemas.common import ORMModel
from teky.resume.models import TailoredSnapshot


class ResumeVersionOut(ORMModel):
    id: uuid.UUID
    job_id: uuid.UUID | None
    source_fact_ids: list[str]
    verified: bool
    tailored: TailoredSnapshot | None
    created_at: datetime
    updated_at: datetime
