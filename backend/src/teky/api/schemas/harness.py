import uuid
from datetime import date, datetime
from typing import Literal

from pydantic import AwareDatetime, BaseModel, Field

from teky.api.schemas.common import ORMModel
from teky.apply.profile import BankAnswer, SalaryRange
from teky.domain.enums import AtsProvider, MeaningDecider


class HarnessAccountIn(BaseModel):
    tenant: str = Field(min_length=1, max_length=255)
    provider: AtsProvider
    email: str = Field(min_length=1, max_length=320)
    password: str = Field(min_length=1, max_length=256)
    verified_at: AwareDatetime | None = None
    link_opened_at: AwareDatetime | None = None
    last_used_at: AwareDatetime | None = None
    # When the harness made it: the cutoff for its confirmation email.
    created_at: AwareDatetime | None = None
    password_reset_at: AwareDatetime | None = None
    verify_resent_at: AwareDatetime | None = None
    register_tried_at: AwareDatetime | None = None


class HarnessAccountState(ORMModel):
    tenant: str
    provider: AtsProvider
    email: str
    verified_at: datetime | None
    link_opened_at: datetime | None
    last_used_at: datetime | None
    created_at: datetime
    password_reset_at: datetime | None = None
    verify_resent_at: datetime | None = None
    register_tried_at: datetime | None = None


class HarnessAccountOut(HarnessAccountState):
    # Each install has its own secret key, so the password travels decrypted, only over TLS
    # behind Access.
    password: str


class HarnessSyncOut(BaseModel):
    result: Literal["created", "updated", "kept", "conflict"]
    # The account as stored after the sync; on a conflict, the one that was kept.
    account: HarnessAccountState


class HarnessMeaning(ORMModel):
    wording: str
    group_id: uuid.UUID
    decided_by: MeaningDecider
    model: str | None
    prompt_version: int | None
    created_at: datetime
    updated_at: datetime


class HarnessPreferences(BaseModel):
    tick_terms_boxes: bool
    fill_essay_drafts: bool
    travel_ok: bool | None


class HarnessProfileAnswers(BaseModel):
    """What a practice run needs to answer forms the way his real ones are: the profile's
    answers, a few preferences and the question-grouping verdicts."""

    answer_bank: list[BankAnswer]
    salary_expectation: SalaryRange | None
    willing_to_relocate: bool
    earliest_start: date | None
    ask_each_time: list[str]
    # None when the preferences file is missing or broken: the harness then keeps its own.
    preferences: HarnessPreferences | None
    meanings: list[HarnessMeaning]
