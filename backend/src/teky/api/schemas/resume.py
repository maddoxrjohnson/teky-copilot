import uuid
from datetime import datetime
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from teky.api.schemas.common import ORMModel
from teky.resume.importer import ImportState, ProfileDraft
from teky.resume.interview import MAX_ANSWERS, MAX_ANSWERS_CHARS, RoleAnswer
from teky.resume.models import MasterResume, TailoredSnapshot


class ResumeVersionOut(ORMModel):
    id: uuid.UUID
    job_id: uuid.UUID | None
    source_fact_ids: list[str]
    verified: bool
    tailored: TailoredSnapshot | None
    # The user's uploaded PDF, unchanged.
    original: bool
    created_at: datetime
    updated_at: datetime


class ResumeImportOut(BaseModel):
    """An uploaded resume being read into drafts, which are saved only once the user confirms
    them. "none" until a PDF is uploaded."""

    model_config = ConfigDict(json_schema_serialization_defaults_required=True)

    status: Literal["none", "reading", "ready", "failed"]
    uploaded_at: datetime | None = None
    error: str | None = None
    master: MasterResume | None = None
    profile: ProfileDraft | None = None
    warnings: list[str] = []
    # True once the master was saved after this read.
    confirmed: bool = False

    @classmethod
    def of(cls, state: ImportState | None) -> "ResumeImportOut":
        if state is None:
            return cls(status="none")
        return cls(
            status=state.status,
            uploaded_at=state.uploaded_at,
            error=state.error,
            master=state.master,
            profile=state.profile,
            warnings=state.warnings,
            confirmed=state.confirmed,
        )


class RoleQuestionsIn(BaseModel):
    """The questions answered so far about a role, so the next ones follow up on them."""

    model_config = ConfigDict(extra="forbid")

    # Loose, so skipped questions can't make the body grow without limit.
    answers: list[RoleAnswer] = Field(default=[], max_length=100)

    @field_validator("answers")
    @classmethod
    def _within_limits(cls, answers: list[RoleAnswer]) -> list[RoleAnswer]:
        # Skipped questions come back blank and cost nothing, so they don't count.
        answered = [answer for answer in answers if answer.answer.strip()]
        if len(answered) > MAX_ANSWERS:
            raise ValueError(f"at most {MAX_ANSWERS} answers")
        # Questions and answers both go into the prompt.
        if sum(len(a.question) + len(a.answer) for a in answered) > MAX_ANSWERS_CHARS:
            raise ValueError(f"at most {MAX_ANSWERS_CHARS} characters of questions and answers")
        return answers


class RoleQuestionsOut(BaseModel):
    questions: list[str]


class RoleBulletsIn(RoleQuestionsIn):
    @model_validator(mode="after")
    def _something_answered(self) -> Self:
        if not any(answer.answer.strip() for answer in self.answers):
            raise ValueError("answer at least one question first")
        return self


class DroppedBullet(BaseModel):
    text: str
    # Why it can't be shown: something in it isn't backed by the answers.
    reason: str


class RoleBulletsOut(BaseModel):
    bullets: list[str]
    dropped: list[DroppedBullet]
