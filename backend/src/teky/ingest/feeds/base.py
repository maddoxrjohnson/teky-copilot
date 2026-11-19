from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol

import httpx

from teky.config import Settings
from teky.domain.jobs import JobPosting
from teky.preferences import Preferences


@dataclass(frozen=True, slots=True)
class Fetched:
    postings: list[JobPosting]
    # Where the next read starts; kept only once this one's jobs are saved.
    cursor: dict[str, Any]


class Feed(Protocol):
    """A public job list. Teky reads the list itself and never a job's own link."""

    @property
    def name(self) -> str: ...

    # Its jobs are internships, which the user asked for by turning it on.
    @property
    def internships(self) -> bool: ...

    async def fetch(
        self,
        http: httpx.AsyncClient,
        settings: Settings,
        prefs: Preferences,
        *,
        cursor: dict[str, Any],
        now: datetime,
    ) -> Fetched: ...
