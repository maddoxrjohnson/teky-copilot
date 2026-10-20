from typing import Any
from urllib.parse import quote

import httpx

from teky.ats.base import AtsJob, Board, html_to_text, parse_timestamp, workplace_from_text
from teky.domain.enums import AtsProvider, Workplace

API = "https://api.ashbyhq.com/posting-api/job-board"

_WORKPLACES = {"Remote": Workplace.REMOTE, "Hybrid": Workplace.HYBRID, "OnSite": Workplace.ONSITE}


async def probe(http: httpx.AsyncClient, slug: str) -> Board | None:
    response = await http.get(f"{API}/{quote(slug, safe='')}")
    if response.status_code == 404:
        return None
    response.raise_for_status()
    return Board(AtsProvider.ASHBY, slug) if "jobs" in response.json() else None


async def fetch_jobs(http: httpx.AsyncClient, slug: str) -> list[AtsJob]:
    response = await http.get(
        f"{API}/{quote(slug, safe='')}", params={"includeCompensation": "true"}
    )
    response.raise_for_status()
    jobs = response.json().get("jobs", [])
    return [_job(slug, item) for item in jobs if item.get("isListed", True)]


def _job(slug: str, item: dict[str, Any]) -> AtsJob:
    location = item.get("location") or None
    workplace = _WORKPLACES.get(item.get("workplaceType") or "")
    if workplace is None:
        workplace = Workplace.REMOTE if item.get("isRemote") else workplace_from_text(location)
    return AtsJob(
        provider=AtsProvider.ASHBY,
        slug=slug,
        job_id=item["id"],
        title=item["title"].strip(),
        location=location,
        workplace=workplace,
        description_text=item.get("descriptionPlain") or html_to_text(item.get("descriptionHtml")),
        apply_url=item.get("applyUrl") or item["jobUrl"],
        posted_at=parse_timestamp(item.get("publishedAt")),
        raw=item,
    )
