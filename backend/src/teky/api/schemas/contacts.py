import uuid
from datetime import date, datetime

from pydantic import BaseModel, ConfigDict, Field

from teky.api.schemas.common import ORMModel
from teky.domain.enums import ContactKind, EmailStatus


class ContactOut(ORMModel):
    id: uuid.UUID
    company_id: uuid.UUID
    full_name: str
    title: str | None
    team: str | None
    kind: ContactKind
    email: str | None
    email_status: EmailStatus
    email_confidence: float | None
    linkedin_url: str | None
    github_login: str | None
    source: str
    source_url: str | None
    confidence: float
    alumni: bool
    notes: str | None
    discovered_at: datetime
    edited_at: datetime | None
    replied_at: datetime | None
    check_in_on: date | None
    check_in_note: str | None
    created_at: datetime
    updated_at: datetime


class RankedContact(ContactOut):
    rank: int
    rank_reason: str


class ContactPatch(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    full_name: str | None = Field(None, min_length=1, max_length=300)
    title: str | None = Field(None, max_length=300)
    team: str | None = Field(None, max_length=200)
    kind: ContactKind | None = None
    alumni: bool | None = None
    email: str | None = Field(None, max_length=320, pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
    # Defaults to verified when the email itself is corrected: the user knows best.
    email_status: EmailStatus | None = None
    notes: str | None = None
    # When Teky drafts the check-in email; null clears it.
    check_in_on: date | None = None
    check_in_note: str | None = None


class DiscoverRequest(BaseModel):
    # Ranks for this application's team and searches for its hiring manager.
    application_id: uuid.UUID | None = None


class DiscoverQueued(BaseModel):
    company_id: uuid.UUID
    queued: bool
