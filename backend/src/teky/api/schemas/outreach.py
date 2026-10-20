import uuid
from datetime import datetime

from pydantic import AliasPath, Field

from teky.api.schemas.common import ORMModel
from teky.domain.enums import OutreachChannel
from teky.domain.outreach import OutreachStatus


class RecipientOut(ORMModel):
    contact_id: uuid.UUID = Field(validation_alias="id")
    full_name: str
    title: str | None
    email: str | None
    linkedin_url: str | None
    company_name: str = Field(validation_alias=AliasPath("company", "name"))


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
    recipient: RecipientOut = Field(validation_alias="contact")
