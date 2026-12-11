import uuid
from datetime import datetime

from pydantic import AliasPath, BaseModel, ConfigDict, Field, computed_field

from teky.api.schemas.common import ErrorBody, ORMModel
from teky.apply.adapters.base import FieldFill
from teky.apply.form import FormField
from teky.apply.sheet import Answer, Unanswered
from teky.domain.applications import ApplicationOutcome, ApplicationStatus, InterviewKind
from teky.domain.enums import ApplicationChannel, ResumeMode
from teky.services.applying import AnswerEdit, Blocker, StartSave
from teky.services.applying.propagate import Propagated
from teky.services.workflow import fills_in_chrome_only


class JobSummary(ORMModel):
    id: uuid.UUID
    title: str
    company_id: uuid.UUID
    company_name: str = Field(validation_alias=AliasPath("company", "name"))
    location: str | None
    apply_url: str
    fit_score: float | None


class ApplicationOut(ORMModel):
    id: uuid.UUID
    job_id: uuid.UUID
    status: ApplicationStatus
    channel: ApplicationChannel
    resume_version_id: uuid.UUID | None
    # This application's own choice of resume; null follows the preferences.
    resume_mode: ResumeMode | None
    failure_reason: str | None
    submitted_at: datetime | None
    # When the submit button was clicked; set even if no confirmation followed.
    applied_at: datetime | None
    submit_live: bool
    handed_off_at: datetime | None
    # Filled in from the application's events by the routes, not read off the row.
    sent_to_chrome: bool = False
    captcha_held: bool = False
    outcome: ApplicationOutcome
    outcome_at: datetime | None
    practice: bool
    created_at: datetime
    updated_at: datetime
    job: JobSummary

    @computed_field  # type: ignore[prop-decorator]
    @property
    def chrome_only(self) -> bool:
        """Teky's own browser never opens it; only the user's Chrome fills it."""
        return fills_in_chrome_only(self.job.apply_url)


class ApplicationCreate(BaseModel):
    """The channel comes from the job, so no client can send a board-only job down the ATS path."""

    model_config = ConfigDict(extra="forbid")

    job_id: uuid.UUID


class ResumeModeIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # Null goes back to following the preferences.
    mode: ResumeMode | None


class ResumeModeSet(BaseModel):
    application_id: uuid.UUID
    resume_mode: ResumeMode | None
    # The mode the application's next resume is made with.
    effective_mode: ResumeMode
    # True when a new resume is on its way; false when the attached one already fits the mode,
    # or a tailor job for the application was already queued or running.
    queued: bool
    # The application's updated_at with the change saved, for the page to watch from.
    updated_at: datetime


class TailorQueued(BaseModel):
    application_id: uuid.UUID
    # False when a tailor job for the application was already queued or running.
    queued: bool


class ApplicationExists(ErrorBody):
    # Absent if the application was deleted between the insert and the lookup of its id.
    application_id: uuid.UUID | None = None


class HandoffQueued(BaseModel):
    application_id: uuid.UUID
    # False when a window for the application is already open or about to be.
    queued: bool


class PrepareQueued(BaseModel):
    application_id: uuid.UUID
    # False when a prepare job for the application was already queued or running.
    queued: bool


class PreparedField(FormField):
    # Whether review may offer to save his answer for every job asking this exact question.
    rememberable: bool
    # Whether that offer starts ticked: not where a wrong answer kept would cost more than asking.
    remember_by_default: bool
    # Whether review may offer to save his answer to his records: a school's start they lack.
    savable_to_records: bool


class PreparedFormOut(BaseModel):
    application_id: uuid.UUID
    adapter: str
    form_url: str
    prepared_at: datetime
    edited_at: datetime | None
    fields: list[PreparedField]
    answers: list[Answer]
    unanswered: list[Unanswered]
    # Why the form went to a person when it was prepared; empty when it went to review.
    blockers: list[Blocker]
    # What the page showed for each answer, read back after filling.
    fill_report: list[FieldFill]
    # Keys of required fields that still have no answer, edits included.
    missing_required: list[str]
    has_screenshot: bool
    # A screenshot from the end of the last submit or dry run.
    has_final_screenshot: bool
    confirmation_text: str | None
    # After an edit: where his answer was copied to on his other waiting forms.
    propagated: Propagated = Field(default_factory=Propagated)
    # Only on an edit: what became of each school start he asked to save to his records.
    to_records: list[StartSave] = Field(default_factory=list)


class AnswersPatch(BaseModel):
    answers: list[AnswerEdit] = Field(min_length=1)


class InterviewIn(BaseModel):
    kind: InterviewKind
    note: str | None = Field(None, max_length=500)


class OutcomePatch(BaseModel):
    outcome: ApplicationOutcome
    note: str | None = Field(None, max_length=500)
