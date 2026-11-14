import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict

from teky.api.schemas.common import ORMModel
from teky.resume.importer import ImportState, ProfileDraft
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
