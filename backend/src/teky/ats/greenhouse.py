from typing import Any
from urllib.parse import quote

import httpx

from teky.ats.base import AtsJob, Board, html_to_text, parse_timestamp, workplace_from_text
from teky.domain.enums import AtsProvider

API = "https://boards-api.greenhouse.io/v1/boards"


async def probe(http: httpx.AsyncClient, slug: str) -> Board | None:
    response = await http.get(f"{API}/{quote(slug, safe='')}")
    if response.status_code == 404:
        return None
    response.raise_for_status()
    return Board(AtsProvider.GREENHOUSE, slug, response.json().get("name"))


async def fetch_jobs(http: httpx.AsyncClient, slug: str) -> list[AtsJob]:
    response = await http.get(f"{API}/{quote(slug, safe='')}/jobs", params={"content": "true"})
    response.raise_for_status()
    return [_job(slug, item) for item in response.json().get("jobs", [])]


def _job(slug: str, item: dict[str, Any]) -> AtsJob:
    location = (item.get("location") or {}).get("name") or None
    return AtsJob(
        provider=AtsProvider.GREENHOUSE,
        slug=slug,
        job_id=str(item["id"]),
        title=item["title"].strip(),
        location=location,
        workplace=workplace_from_text(location),
        description_text=html_to_text(item.get("content")),
        apply_url=item["absolute_url"],
        posted_at=parse_timestamp(item.get("first_published") or item.get("updated_at")),
        raw=item,
    )
