import uuid
from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, Field

from teky.api.schemas.common import ORMModel
from teky.domain.applications import ApplicationStatus
from teky.domain.enums import ApplicationChannel, OutreachChannel, ReviewKind, ReviewStatus
from teky.domain.outreach import OutreachStatus


class FormSummary(BaseModel):
    prepared_at: datetime
    # Problems found when the form was filled, which edits since then may have settled.
    blockers: int
    missing_required: int
    # Answers Teky filled but wasn't sure of, like the essay drafts it fills when asked to.
    to_check: int


class ApplicationSubject(BaseModel):
    type: Literal["application"]
    application_id: uuid.UUID
    job_id: uuid.UUID
    job_title: str
    company_name: str
    channel: ApplicationChannel
    fit_score: float | None
    status: ApplicationStatus
    resume_version_id: uuid.UUID | None
    # Null until the form has been prepared in a browser.
    form: FormSummary | None


class OutreachSubject(BaseModel):
    type: Literal["outreach"]
    draft_id: uuid.UUID
    contact_id: uuid.UUID
    contact_name: str
    company_name: str
    channel: OutreachChannel
    subject: str | None
    # Where an approved email goes: the address as it was when drafted or last saved.
    to_email: str | None
    status: OutreachStatus
    # Why an email can't be approved straight from the queue: the check flagged something or
    # the address moved, and the drawer is where those get acknowledged or fixed.
    approval_blocker: str | None


type ReviewSubject = Annotated[ApplicationSubject | OutreachSubject, Field(discriminator="type")]


class ReviewItemOut(ORMModel):
    id: uuid.UUID
    kind: ReviewKind
    status: ReviewStatus
    subject_id: uuid.UUID
    reason: str | None
    notes: str | None
    created_at: datetime
    resolved_at: datetime | None
    # Null only if the subject was deleted out from under the review.
    subject: ReviewSubject | None = None


class ReviewDecision(BaseModel):
    notes: str | None = None
    # Needed to approve an email whose draft check or address raised warnings.
    acknowledge_warnings: bool = False
    # An ATS application only: submit this one for real even while dry run is on.
    submit_for_real: bool = False
