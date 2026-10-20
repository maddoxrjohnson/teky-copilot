import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from teky.api.schemas.common import ORMModel
from teky.apply.answers import Answer, Unanswered
from teky.apply.form import FormField
from teky.domain.applications import ApplicationStatus
from teky.domain.enums import JobSource
from teky.domain.jobs import DESCRIPTION_MAX_CHARS, DESCRIPTION_MIN_CHARS
from teky.domain.outreach import OutreachStatus


class PairingCreate(BaseModel):
    label: str | None = Field(default=None, max_length=100)


class PairingCreated(BaseModel):
    id: uuid.UUID
    # Shown this once; only its hash is stored.
    token: str
    label: str | None
    created_at: datetime


class PairingOut(ORMModel):
    id: uuid.UUID
    label: str | None
    created_at: datetime
    last_used_at: datetime | None
    revoked_at: datetime | None


class CopilotMe(BaseModel):
    ok: Literal[True] = True
    pairing_id: uuid.UUID


class QueuedJob(BaseModel):
    title: str
    company: str
    location: str | None
    url: str
    platform: JobSource | None


class QueuedApplication(BaseModel):
    application_id: uuid.UUID
    job: QueuedJob
    # Relative to the API; null when the approved resume has no PDF.
    resume_pdf_url: str | None
    approved_at: datetime


class MatchRequest(BaseModel):
    url: str = Field(max_length=4000)
    title: str | None = Field(default=None, max_length=500)
    company: str | None = Field(default=None, max_length=300)


class MatchOut(BaseModel):
    application_id: uuid.UUID
    confidence: float


class JobMatchOut(BaseModel):
    job_id: uuid.UUID
    title: str
    company: str
    fit_score: float | None
    confidence: float


class ListingDescription(BaseModel):
    """The description text the extension read off the listing the user has open."""

    text: str = Field(min_length=DESCRIPTION_MIN_CHARS, max_length=DESCRIPTION_MAX_CHARS)
    page_url: str = Field(max_length=4000)


class DescriptionSaved(BaseModel):
    job_id: uuid.UUID
    chars: int
    rescore_queued: bool


class PageField(FormField):
    """A FormField as the extension reads it off the page."""

    # Only ever a request body, so the client gets one type and not an input/output pair.
    model_config = ConfigDict(json_schema_mode_override="validation")


class AnswersRequest(BaseModel):
    fields: list[PageField] = Field(max_length=500)


class AnswersOut(BaseModel):
    answers: list[Answer]
    unanswered: list[Unanswered]


class FilledReport(BaseModel):
    filled: int = Field(ge=0)
    flagged: int = Field(ge=0)
    page_url: str = Field(max_length=4000)


class SubmittedOut(BaseModel):
    application_id: uuid.UUID
    status: ApplicationStatus
    submitted_at: datetime | None
    applied_at: datetime | None


class OutreachContact(BaseModel):
    name: str
    title: str | None
    company: str
    profile_url: str | None


class LinkedInDraft(BaseModel):
    draft_id: uuid.UUID
    contact: OutreachContact
    body: str
    # Whether the body fits in a connection request's note, or only in a message.
    note_fits: bool


class SentOut(BaseModel):
    draft_id: uuid.UUID
    status: OutreachStatus
    sent_at: datetime | None
