from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

from teky.ats.resolver import location_agreement
from teky.config import Settings
from teky.domain.enums import JobSource, Workplace
from teky.domain.jobs import JobPosting
from teky.ingest.feeds.base import Fetched
from teky.ingest.parsers.common import clean, guess_workplace
from teky.preferences import Preferences

# The repos' own data file, which their README is built from. GitHub serves it with an ETag.
RAW = "https://raw.githubusercontent.com/{owner}/{repo}/{branch}/.github/scripts/listings.json"
# Simplify dates a listing at midnight and reopens old ones, so each read looks back this far
# past the last; jobs already in are skipped by id.
LOOKBACK = timedelta(days=3)


@dataclass(frozen=True, slots=True)
class SimplifyFeed:
    name: str
    repo: str
    internships: bool = False
    owner: str = "SimplifyJobs"
    branch: str = "dev"

    @property
    def url(self) -> str:
        return RAW.format(owner=self.owner, repo=self.repo, branch=self.branch)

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
        listings = response.json()
        if not isinstance(listings, list):
            raise ValueError(f"{self.name} is not a list of jobs")
        seen_through = cursor.get("seen_through")
        # A list turned back on after weeks starts over rather than flooding scoring.
        since = int((now - timedelta(days=settings.feed_first_run_days)).timestamp())
        if isinstance(seen_through, int):
            since = max(since, seen_through - int(LOOKBACK.total_seconds()))
        listings = [item for item in listings if isinstance(item, dict)]
        newest = max([_seen(item) for item in listings], default=0)
        if isinstance(seen_through, int):
            newest = max(newest, seen_through)
        postings = [
            posting
            for item in listings
            if _seen(item) > since and (posting := self._posting(item, prefs)) is not None
        ]
        # Capped, so a date in milliseconds can't put every later listing behind the cursor.
        seen = min(newest, int(now.timestamp()))
        etag = response.headers.get("ETag")
        return Fetched(postings, {**cursor, "etag": etag, "seen_through": seen})

    def _posting(self, item: dict[str, Any], prefs: Preferences) -> JobPosting | None:
        if item.get("active") is not True or item.get("is_visible") is False:
            return None
        company = _text(item.get("company_name"))
        title = _text(item.get("title"))
        link = item.get("url")
        listing_id = item.get("id")
        if not (company and title and isinstance(link, str) and isinstance(listing_id, str)):
            return None
        places = [p for p in (_text(p) for p in item.get("locations") or []) if p]
        location = _likeliest(places, prefs)
        raw: dict[str, Any] = {"via": "feed", "feed": self.name, "link": link}
        if category := _text(item.get("category")):
            raw["category"] = category
        if self.internships:
            raw["internship"] = True
        return JobPosting(
            company_name=company,
            title=title,
            apply_url=link,
            source=JobSource.AGGREGATOR,
            external_id=f"{self.name}:{listing_id}",
            url=link,
            location=location,
            workplace=guess_workplace(location),
            posted_at=_when(_posted(item)),
            raw=raw,
        )


def _text(value: Any) -> str:
    return clean(value) if isinstance(value, str) else ""


def _posted(item: dict[str, Any]) -> int:
    value = item.get("date_posted")
    return value if isinstance(value, int) else 0


def _when(timestamp: int) -> datetime | None:
    if not timestamp:
        return None
    try:
        return datetime.fromtimestamp(timestamp, UTC)
    except (ValueError, OverflowError, OSError):
        return None


def _seen(item: dict[str, Any]) -> int:
    updated = item.get("date_updated")
    return max(_posted(item), updated if isinstance(updated, int) else 0)


def _likeliest(places: list[str], prefs: Preferences) -> str | None:
    # A job open in several cities keeps the one the user most wants, so the location check
    # doesn't turn it down for the others.
    if len(places) < 2 or not prefs.locations:
        return places[0] if places else None
    return max(
        places,
        key=lambda place: max(
            location_agreement(wanted, Workplace.UNKNOWN, place, guess_workplace(place))[0]
            for wanted in prefs.locations
        ),
    )


NEW_GRAD = SimplifyFeed("simplify_new_grad", "New-Grad-Positions")
INTERNSHIPS = SimplifyFeed("simplify_internships", "Summer2027-Internships", internships=True)
# vanshb03's lists keep Simplify's file; every link in them is a go.vansh.nyc redirect.
VANSH_NEW_GRAD = SimplifyFeed("vansh_new_grad", "New-Grad-2027", owner="vanshb03")
VANSH_INTERNSHIPS = SimplifyFeed(
    "vansh_internships", "Summer2027-Internships", internships=True, owner="vanshb03"
)
