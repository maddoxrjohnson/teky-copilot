import uuid
from datetime import datetime

from pydantic import AliasPath, BaseModel, Field

from teky.api.schemas.common import ORMModel
from teky.domain.enums import EmailStatus, OutreachChannel
from teky.domain.outreach import OutreachKind, OutreachStatus


class RecipientOut(ORMModel):
    contact_id: uuid.UUID = Field(validation_alias="id")
    full_name: str
    title: str | None
    email: str | None
    email_status: EmailStatus
    linkedin_url: str | None
    company_name: str = Field(validation_alias=AliasPath("company", "name"))


class OutreachDraftOut(ORMModel):
    id: uuid.UUID
    contact_id: uuid.UUID
    application_id: uuid.UUID | None
    channel: OutreachChannel
    kind: OutreachKind | None
    status: OutreachStatus
    subject: str | None
    body: str
    # Where the email goes once approved; LinkedIn drafts have none.
    to_email: str | None
    to_name: str | None
    fact_ids: list[str]
    # What the truthfulness and style check found; empty when the draft passed.
    violations: list[str]
    follow_up_of_id: uuid.UUID | None
    scheduled_for: datetime | None
    sent_at: datetime | None
    replied_at: datetime | None
    bounced_at: datetime | None
    failure_reason: str | None
    created_at: datetime
    updated_at: datetime
    recipient: RecipientOut = Field(validation_alias="contact")


class OutreachDraftCreate(BaseModel):
    contact_id: uuid.UUID
    kind: OutreachKind


class OutreachDraftPatch(BaseModel):
    subject: str | None = Field(None, max_length=500, pattern=r"^[^\r\n]*$")
    body: str | None = Field(None, min_length=1, max_length=10_000)


class FollowUpOut(ORMModel):
    id: uuid.UUID
    status: OutreachStatus
    scheduled_for: datetime | None
    sent_at: datetime | None


class ThreadStatusOut(BaseModel):
    draft_id: uuid.UUID
    status: OutreachStatus
    gmail_thread_id: str | None
    sent_at: datetime | None
    replied_at: datetime | None
    bounced_at: datetime | None
    thread_checked_at: datetime | None
    # The one automated follow-up, once drafted.
    follow_up: FollowUpOut | None
    # Set when Gmail can't send right now, with what to do about it.
    send_blocker: str | None
