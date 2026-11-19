from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

import httpx

from teky.ats.base import html_to_text
from teky.ats.resolver import countries
from teky.config import Settings
from teky.domain.enums import JobSource, Workplace
from teky.domain.jobs import JobPosting
from teky.ingest.feeds.base import Fetched
from teky.ingest.parsers.common import clean
from teky.preferences import Preferences

# Jobicy's fair use (github.com/Jobicy/remote-jobs-api): no new pass more often than hourly, and
# keep Jobicy credited with its job link, kept in raw["link"]. It is the apply link until linking
# finds the job's own ATS page, which fits its terms: apply buttons lead to the original posting.
API = "https://jobicy.com/api/jobs"
# The API lists remote jobs from the last 7 days, newest first, in pages of up to 100.
PAGE_SIZE = 100
MAX_PAGES = 5
LOOKBACK = timedelta(days=1)
# Its "tag" searches the whole posting, and takes 3 to 50 characters.
TAG_MIN, TAG_MAX = 3, 50
# Jobicy's slugs for the countries the resolver can name.
_GEOS = {"us": "usa", "united kingdom": "uk", "england": "uk"} | {
    name: name.replace(" ", "-")
    for name in (
        "canada", "mexico", "brazil", "argentina", "costa rica", "uk", "ireland", "germany",
        "france", "spain", "portugal", "netherlands", "poland", "romania", "philippines",
        "singapore", "japan", "australia", "israel",
    )
}  # fmt: skip


@dataclass(frozen=True, slots=True)
class JobicyFeed:
    name: str = "jobicy"
    internships: bool = False

    async def fetch(
        self,
        http: httpx.AsyncClient,
        settings: Settings,
        prefs: Preferences,
        *,
        cursor: dict[str, Any],
        now: datetime,
    ) -> Fetched:
        seen = dict(cursor.get("seen_through") or {})
        postings: dict[str, JobPosting] = {}
        for params in queries(prefs):
            key = "&".join(f"{k}={v}" for k, v in sorted(params.items()))
            # A search turned on after weeks off starts over rather than flooding scoring.
            newest = since = now - timedelta(days=settings.feed_first_run_days)
            if isinstance(seen.get(key), int):
                newest = max(since, datetime.fromtimestamp(seen[key], now.tzinfo))
                since = max(since, newest - LOOKBACK)
            for job in await self._read(http, params, since):
                posted = _when(job.get("pubDate"))
                if posted is None or posted < since:
                    continue
                newest = max(newest, posted)
                if (posting := self._posting(job, posted)) is not None:
                    postings.setdefault(posting.external_id, posting)
            seen[key] = int(min(newest, now).timestamp())
        return Fetched(list(postings.values()), {**cursor, "seen_through": seen})

    async def _read(
        self, http: httpx.AsyncClient, params: dict[str, str], since: datetime
    ) -> list[dict[str, Any]]:
        jobs: list[dict[str, Any]] = []
        page: dict[str, str] = {}
        for _ in range(MAX_PAGES):
            response = await http.get(API, params={**params, **page})
            response.raise_for_status()
            body = response.json()
            if not isinstance(body, dict) or body.get("success") is False:
                raise ValueError(f"{self.name} answered with an error")
            found = [job for job in body.get("jobs") or [] if isinstance(job, dict)]
            jobs += found
            # Newest first, so a page reaching past the last read is the last one needed.
            oldest = _when(found[-1].get("pubDate")) if found else None
            following = body.get("nextCursor")
            if not isinstance(following, str) or oldest is None or oldest < since:
                break
            page = {"cursor": following}
        return jobs

    def _posting(self, job: dict[str, Any], posted: datetime) -> JobPosting | None:
        company = _text(job.get("companyName"))
        title = _text(job.get("jobTitle"))
        link = job.get("url")
        job_id = job.get("id")
        if not (company and title and isinstance(link, str) and isinstance(job_id, int)):
            return None
        places = [p for p in (clean(p) for p in _text(job.get("jobGeo")).split(",")) if p]
        description = job.get("jobDescription")
        return JobPosting(
            company_name=company,
            title=title,
            apply_url=link,
            source=JobSource.AGGREGATOR,
            external_id=f"{self.name}:{job_id}",
            url=link,
            # "Hong Kong; Singapore; USA" reads as three places it can be done from.
            location="; ".join(places) or None,
            workplace=Workplace.REMOTE,
            description=html_to_text(description) if isinstance(description, str) else None,
            posted_at=posted,
            raw={"via": "feed", "feed": self.name, "link": link},
        )


def queries(prefs: Preferences) -> list[dict[str, str]]:
    """One search per wanted title, in the one country the user's locations agree on."""
    named = {
        country
        for place in prefs.locations
        for country in countries(place, Workplace.UNKNOWN)
        if country
    }
    geo = _GEOS.get(named.pop()) if len(named) == 1 else None
    tags: dict[str, str] = {}
    for title in prefs.titles:
        tag = clean(title)
        if len(tag) > TAG_MAX:
            tag = tag[: TAG_MAX + 1].rsplit(" ", 1)[0]
        if TAG_MIN <= len(tag) <= TAG_MAX:
            tags.setdefault(tag.lower(), tag)
    where = {"geo": geo} if geo else {}
    return [{"count": str(PAGE_SIZE), "tag": tag, **where} for tag in tags.values()]


def _text(value: Any) -> str:
    return clean(value) if isinstance(value, str) else ""


def _when(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        posted = datetime.fromisoformat(value)
    except ValueError:
        return None
    return posted if posted.tzinfo else None


JOBICY = JobicyFeed()
