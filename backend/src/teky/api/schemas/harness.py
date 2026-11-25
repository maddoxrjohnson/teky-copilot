from datetime import datetime
from typing import Literal

from pydantic import AwareDatetime, BaseModel, Field

from teky.api.schemas.common import ORMModel
from teky.domain.enums import AtsProvider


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


class HarnessAccountOut(HarnessAccountState):
    # Each install has its own secret key, so the password travels decrypted, only over TLS
    # behind Access.
    password: str


class HarnessSyncOut(BaseModel):
    result: Literal["created", "updated", "kept", "conflict"]
    # The account as stored after the sync; on a conflict, the one that was kept.
    account: HarnessAccountState
