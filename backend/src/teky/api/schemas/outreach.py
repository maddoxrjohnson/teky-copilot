import uuid
from datetime import datetime

from teky.api.schemas.common import ORMModel
from teky.domain.enums import OutreachChannel
from teky.domain.outreach import OutreachStatus


class OutreachDraftOut(ORMModel):
    id: uuid.UUID
    contact_id: uuid.UUID
    application_id: uuid.UUID | None
    channel: OutreachChannel
    status: OutreachStatus
    subject: str | None
    body: str
    scheduled_for: datetime | None
    sent_at: datetime | None
    created_at: datetime
    updated_at: datetime
