import uuid
from datetime import datetime

from teky.api.schemas.common import ORMModel
from teky.domain.enums import AtsProvider


class CompanyOut(ORMModel):
    id: uuid.UUID
    name: str
    domain: str | None
    ats_provider: AtsProvider | None
    ats_slug: str | None
    careers_url: str | None
    created_at: datetime
