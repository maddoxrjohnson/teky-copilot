import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

from teky.config import Settings
from teky.domain.enums import JobSource
from teky.domain.jobs import JobPosting
from teky.ingest.feeds.base import Fetched
from teky.ingest.parsers.common import clean, guess_workplace
from teky.preferences import Preferences

_CELL_SPLIT = re.compile(r"(?<!\\)\|")
_AGE = re.compile(r"^(\d+)\s*(mo|m|h|d|w|y)$")
_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_AGE_UNITS = {
    "m": timedelta(minutes=1),
    "h": timedelta(hours=1),
    "d": timedelta(days=1),
    "w": timedelta(weeks=1),
    "mo": timedelta(days=30),
    "y": timedelta(days=365),
}


@dataclass(frozen=True, slots=True)
class Row:
    listing_id: str
    company: str
    title: str
    # As the list gives it, which may be a redirect Teky never follows.
    link: str
    location: str | None
    posted: datetime | None
    # The ATS page the link names, when that can be read off the link itself.
    apply_url: str | None = None
    # "Remote", "Hybrid" or "On Site", when the list says so apart from the location.
    work_model: str | None = None


@dataclass(frozen=True, slots=True)
class ReadmeFeed:
    """A job list kept only as tables in a markdown file."""

    name: str
    url: str
    # Turns an open job's table row, by lowercased column name, into a job; None if it can't.
    read_row: Callable[[dict[str, str], datetime], Row | None]
    # The column every job table has, holding the job's link.
    link_column: str
    internships: bool = False
    # How far each read looks back past the last, when longer than the first run's days.
    lookback: timedelta = timedelta(0)

    async def fetch(
        self,
        http: httpx.AsyncClient,
        settings: Settings,
        prefs: Preferences,
        *,
        cursor: dict[str, Any],
        now: datetime,
    ) -> Fetched:
        headers = {"If-None-Match": cursor["etag"]} if cursor.get("etag") else {}
        response = await http.get(self.url, headers=headers)
        if response.status_code == httpx.codes.NOT_MODIFIED:
            return Fetched([], cursor)
        response.raise_for_status()
        first_run = timedelta(days=settings.feed_first_run_days)
        since = now - first_run
        seen_through = cursor.get("seen_through")
        if isinstance(seen_through, int):
            # Ages count from a job's own post date, and a job can join a list days after it,
            # so each read looks a whole first run back past the last; ids stop repeats.
            # A list turned back on, or fixed, after weeks still doesn't reach further than twice
            # that, so old jobs don't flood scoring.
            back = max(self.lookback, first_run)
            last = datetime.fromtimestamp(seen_through, now.tzinfo)
            since = max(last - back, now - 2 * back)
        listed = False
        open_jobs = read = 0
        postings: dict[str, JobPosting] = {}
        for columns, rows in tables(response.text):
            if self.link_column not in columns:
                continue
            listed = True
            above: dict[str, str] = {}
            for found in rows:
                # A cell of just "↳" repeats the one above it, as for a company's next job.
                cells = {k: above.get(k, v) if v == "↳" else v for k, v in found.items()}
                above = cells
                if closed(cells):
                    continue
                open_jobs += 1
                row = self.read_row(cells, now)
                if row is None:
                    continue
                read += 1
                # Undated jobs come in every read; their id keeps them from coming in twice.
                if row.posted is not None and row.posted < since:
                    continue
                posting = self._posting(row)
                postings.setdefault(posting.external_id, posting)
        # A list that changed shape fails the read, so the cursor stays and the error shows.
        if not listed:
            raise ValueError(f"{self.name}: no table with a {self.link_column!r} column")
        if open_jobs and not read:
            raise ValueError(f"{self.name}: none of its {open_jobs} open jobs could be read")
        etag = response.headers.get("ETag")
        return Fetched(
            list(postings.values()),
            {**cursor, "etag": etag, "seen_through": int(now.timestamp())},
        )

    def _posting(self, row: Row) -> JobPosting:
        raw: dict[str, Any] = {"via": "feed", "feed": self.name, "link": row.link}
        if self.internships:
            raw["internship"] = True
        apply_url = row.apply_url or row.link
        return JobPosting(
            company_name=row.company,
            title=row.title,
            apply_url=apply_url,
            source=JobSource.AGGREGATOR,
            external_id=f"{self.name}:{row.listing_id}",
            url=apply_url,
            location=row.location,
            workplace=guess_workplace(row.location, row.work_model),
            posted_at=row.posted,
            raw=raw,
        )


def tables(markdown: str) -> Iterator[tuple[list[str], list[dict[str, str]]]]:
    """Each table in the file: its lowercased column names, and its rows by them."""
    columns: list[str] | None = None
    previous: list[str] | None = None
    rows: list[dict[str, str]] = []
    for line in (raw.strip() for raw in markdown.splitlines()):
        if not line.startswith("|"):
            if columns is not None:
                yield columns, rows
            columns = previous = None
            continue
        # Only the outer pipes, so an empty last cell ("||") stays a cell.
        inner = line.removeprefix("|").removesuffix("|")
        cells = [cell.strip() for cell in _CELL_SPLIT.split(inner)]
        if columns is None:
            if previous is not None and all(set(c) <= set(":- ") and c for c in cells):
                columns = [clean(c.replace("*", "")).lower() for c in previous]
                rows = []
            previous = cells
            continue
        if len(cells) == len(columns):
            rows.append(dict(zip(columns, cells, strict=True)))
    if columns is not None:
        yield columns, rows


def posted_at(text: str, now: datetime) -> datetime | None:
    """When a job was posted, from an age such as "3d" or "1mo", or a date."""
    text = clean(text).lower()
    if match := _AGE.match(text):
        try:
            return now - int(match[1]) * _AGE_UNITS[match[2]]
        except (OverflowError, ValueError):
            return None
    if _DATE.match(text):
        try:
            return datetime.fromisoformat(text).replace(tzinfo=UTC)
        except ValueError:
            return None
    return None


def closed(cells: dict[str, str]) -> bool:
    # Only a whole cell saying so, so a title like "Closed-Loop Controls Engineer" stays.
    return any("🔒" in cell or clean(cell).lower() == "closed" for cell in cells.values())
