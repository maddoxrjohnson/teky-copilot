import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from teky.api.schemas.common import ORMModel
from teky.apply.form import FormField
from teky.apply.sheet import Answer, Unanswered
from teky.domain.applications import ApplicationStatus
from teky.domain.enums import JobSource
from teky.domain.jobs import DESCRIPTION_MAX_CHARS, DESCRIPTION_MIN_CHARS
from teky.domain.outreach import OutreachStatus
from teky.services.listings import ApplyKind, SendOutcome


class PairingCreate(BaseModel):
    label: str | None = Field(default=None, max_length=100)


class PairingCreated(BaseModel):
    id: uuid.UUID
    # Shown this once; only its hash is stored.
    token: str
    # The address, token and any Cloudflare Access keys in one string for the extension.
    connection_code: str
    label: str | None
    created_at: datetime


class PairingOut(ORMModel):
    id: uuid.UUID
    label: str | None
    created_at: datetime
    last_used_at: datetime | None
    revoked_at: datetime | None
    extension_version: str | None


class CopilotGmail(BaseModel):
    connected: bool
    expired: bool
    expires_soon: bool
    # Where to send the user to connect or reconnect Gmail; null in the demo, which never does.
    connect_url: str | None


class CopilotExtension(BaseModel):
    # Null when this Teky can't read the extension's manifest; then nobody is told to update.
    latest_version: str | None
    download_url: str


class CopilotMe(CopilotExtension):
    ok: Literal[True] = True
    pairing_id: uuid.UUID
    gmail: CopilotGmail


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


class ApplyButton(BaseModel):
    """What the listing's apply button does, as the extension read it without clicking it."""

    kind: ApplyKind
    # The company's page, when the listing names it outright; else Teky looks for the ATS.
    url: str | None = Field(default=None, max_length=4000)


class SentListing(BaseModel):
    """The page the user sent with "Send this job to Teky": a board's listing, or the company's
    apply page that listing's Apply button led to."""

    url: str = Field(max_length=4000)
    title: str | None = Field(default=None, max_length=500)
    company: str | None = Field(default=None, max_length=300)
    location: str | None = Field(default=None, max_length=300)
    text: str | None = Field(
        default=None, min_length=DESCRIPTION_MIN_CHARS, max_length=DESCRIPTION_MAX_CHARS
    )
    apply: ApplyButton | None = None
    # The job sent last from the tab this page was opened from, if the extension remembers one,
    # or the one the user just confirmed.
    job_id: uuid.UUID | None = None
    confirmed: bool = False


class JobSent(BaseModel):
    outcome: SendOutcome
    job_id: uuid.UUID
    title: str
    company: str
    fit_score: float | None
    confidence: float
    # Teky didn't have the job until this send.
    created: bool
    description_saved: bool
    has_description: bool
    # Already found the job's ATS listing, so Teky fills the company's form itself.
    ats_linked: bool
    # One the job already has; the send asks for no other.
    application_id: uuid.UUID | None
    application_status: ApplicationStatus | None
    rescore_queued: bool


class PageField(FormField):
    """A FormField as the extension reads it off the page."""

    # Only ever a request body, so the client gets one type and not an input/output pair.
    model_config = ConfigDict(json_schema_mode_override="validation")

    @field_validator("menu_before")
    @classmethod
    def _never_from_the_page(cls, _: list[str]) -> list[str]:
        # Only Teky's own prepares may vouch for what a menu showed before.
        return []


class AnswersRequest(BaseModel):
    fields: list[PageField] = Field(max_length=500)
    page_url: str | None = Field(default=None, max_length=4000)


class AnswersOut(BaseModel):
    answers: list[Answer]
    unanswered: list[Unanswered]
    # The page had questions nobody approved: Teky saved its answers to the application's form
    # for the user to approve on the dashboard, and filled nothing.
    needs_review: bool = False
    review_url: str | None = None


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
