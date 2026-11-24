import dataclasses
import re
from datetime import UTC, datetime, timedelta
from typing import Any, NamedTuple

import httpx

from teky.ats.base import (
    AtsJob,
    Board,
    html_to_text,
    parse_timestamp,
    search_text,
    workplace_from_text,
)
from teky.domain.enums import AtsProvider

PAGE_SIZE = 20
# A search narrows a board to a handful of pages; without one, huge boards would be thousands.
MAX_PAGES = 5

_POSTED_DAYS_AGO = re.compile(r"posted (\d+) days? ago", re.IGNORECASE)
_MANY_LOCATIONS = re.compile(r"^\d+ locations$", re.IGNORECASE)


class Tenant(NamedTuple):
    tenant: str
    instance: str
    site: str

    @classmethod
    def parse(cls, slug: str) -> "Tenant":
        parts = slug.split("|")
        if len(parts) != 3 or not all(parts):
            raise ValueError(f"workday slug must be tenant|wdN|site, got {slug!r}")
        return cls(*parts)

    @property
    def slug(self) -> str:
        return "|".join(self)

    @property
    def origin(self) -> str:
        return f"https://{self.tenant}.{self.instance}.myworkdayjobs.com"

    @property
    def api(self) -> str:
        return f"{self.origin}/wday/cxs/{self.tenant}/{self.site}"


async def probe(http: httpx.AsyncClient, slug: str) -> Board | None:
    tenant = Tenant.parse(slug)
    response = await _search(http, tenant, limit=1, offset=0, search="")
    # A tenant or site that doesn't exist answers with an error page, not with JSON.
    if response.status_code in (400, 404, 422):
        return None
    response.raise_for_status()
    return Board(AtsProvider.WORKDAY, tenant.slug) if "jobPostings" in response.json() else None


class Search(NamedTuple):
    jobs: list[AtsJob]
    # Workday's own count of matches, which can be more than the pages fetched.
    total: int
    # Postings read, counting any skipped for having no path.
    seen: int = 0

    @property
    def capped(self) -> bool:
        seen = max(self.seen, len(self.jobs))
        return seen >= PAGE_SIZE * MAX_PAGES and self.total > seen


async def fetch_jobs(
    http: httpx.AsyncClient, slug: str, *, search: str | None = None, now: datetime | None = None
) -> list[AtsJob]:
    return (await search_jobs(http, slug, search=search, now=now)).jobs


async def search_jobs(
    http: httpx.AsyncClient,
    slug: str,
    *,
    search: str | None = None,
    now: datetime | None = None,
    pages: int = MAX_PAGES,
) -> Search:
    tenant = Tenant.parse(slug)
    now = now or datetime.now(UTC)
    jobs: list[AtsJob] = []
    seen = 0
    total: int | None = None
    search = search_text(search)
    for _ in range(pages):
        response = await _search(http, tenant, limit=PAGE_SIZE, offset=seen, search=search)
        response.raise_for_status()
        page = response.json()
        # Workday only reports the total on the first page and sends 0 after that.
        total = page.get("total", 0) if total is None else total
        postings = page.get("jobPostings") or []
        seen += len(postings)
        # A posting without a path can't be linked to, and shouldn't fail the whole board.
        jobs.extend(_job(tenant, item, now) for item in postings if item.get("externalPath"))
        if not postings or seen >= total:
            break
    return Search(jobs, total or 0, seen)


async def _search(
    http: httpx.AsyncClient, tenant: Tenant, *, limit: int, offset: int, search: str | None
) -> httpx.Response:
    return await http.post(
        f"{tenant.api}/jobs",
        json={"appliedFacets": {}, "limit": limit, "offset": offset, "searchText": search or ""},
        headers={"Accept": "application/json"},
    )


async def fetch_details(http: httpx.AsyncClient, job: AtsJob) -> AtsJob:
    tenant = Tenant.parse(job.slug)
    response = await http.get(
        f"{tenant.api}{job.raw['externalPath']}", headers={"Accept": "application/json"}
    )
    response.raise_for_status()
    detail = response.json()
    info = detail.get("jobPostingInfo") or {}
    location = info.get("location") or job.location
    return dataclasses.replace(
        job,
        location=location,
        workplace=workplace_from_text(info.get("remoteType"), location),
        description_text=html_to_text(info.get("jobDescription")) or job.description_text,
        apply_url=info.get("externalUrl") or job.apply_url,
        posted_at=parse_timestamp(info.get("startDate")) or job.posted_at,
        raw=job.raw | {"detail": detail},
    )


def parse_posted_on(value: str | None, now: datetime) -> datetime | None:
    if not value:
        return None
    text = value.casefold()
    if "30+" in text:
        return None
    if "today" in text:
        return now
    if "yesterday" in text:
        return now - timedelta(days=1)
    match = _POSTED_DAYS_AGO.search(value)
    return now - timedelta(days=int(match.group(1))) if match else None


def _job(tenant: Tenant, item: dict[str, Any], now: datetime) -> AtsJob:
    path: str = item["externalPath"]
    location = item.get("locationsText") or None
    if location and _MANY_LOCATIONS.match(location):
        location = None
    return AtsJob(
        provider=AtsProvider.WORKDAY,
        slug=tenant.slug,
        # Requisition paths are only unique within a tenant, while ats_job_id is global.
        job_id=f"{tenant.tenant}:{path.rsplit('/', 1)[-1]}",
        title=item["title"].strip(),
        location=location,
        workplace=workplace_from_text(item.get("remoteType"), location),
        description_text=None,
        apply_url=f"{tenant.origin}/{tenant.site}{path}",
        posted_at=parse_posted_on(item.get("postedOn"), now),
        raw=item,
    )
