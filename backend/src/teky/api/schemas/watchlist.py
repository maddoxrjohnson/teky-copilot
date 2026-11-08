import uuid
from datetime import datetime
from typing import Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from teky.api.schemas.common import ORMModel
from teky.domain.enums import AtsProvider


class WatchlistAdd(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # Company.name is a 300-character column.
    name: str | None = Field(default=None, max_length=300)
    careers_url: str | None = Field(default=None, max_length=2000)

    @model_validator(mode="after")
    def _needs_one(self) -> Self:
        self.name = (self.name or "").strip() or None
        self.careers_url = (self.careers_url or "").strip() or None
        if self.name is None and self.careers_url is None:
            raise ValueError("give a company name or a careers page URL")
        return self


class WatchlistPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    watched: bool


class WatchlistRow(ORMModel):
    company_id: uuid.UUID
    name: str
    ats_provider: AtsProvider | None
    ats_slug: str | None
    watched: bool
    watch_source: str | None
    board_polled_at: datetime | None
    board_poll_error: str | None
    open_jobs: int
