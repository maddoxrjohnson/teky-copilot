import dataclasses
from typing import Any
from urllib.parse import quote

import httpx

from teky.ats.base import AtsJob, Board, BoardListing, html_to_text, parse_timestamp
from teky.domain.enums import AtsProvider, Workplace

API = "https://api.smartrecruiters.com/v1/companies"
PAGE_SIZE = 100
MAX_PAGES = 20

_SECTIONS = ("jobDescription", "qualifications", "additionalInformation")


async def probe(http: httpx.AsyncClient, slug: str) -> Board | None:
    # Unknown companies get a 200 with nothing in it, so an empty board counts as a miss.
    response = await http.get(f"{API}/{quote(slug, safe='')}/postings", params={"limit": "1"})
    if response.status_code == 404:
        return None
    response.raise_for_status()
    content = response.json().get("content") or []
    if not content:
        return None
    return Board(AtsProvider.SMARTRECRUITERS, slug, (content[0].get("company") or {}).get("name"))


async def fetch_jobs(http: httpx.AsyncClient, slug: str) -> list[AtsJob]:
    return (await fetch_board(http, slug)).jobs


async def fetch_board(http: httpx.AsyncClient, slug: str) -> BoardListing:
    jobs: list[AtsJob] = []
    for _ in range(MAX_PAGES):
        response = await http.get(
            f"{API}/{quote(slug, safe='')}/postings",
            params={"limit": str(PAGE_SIZE), "offset": str(len(jobs))},
        )
        response.raise_for_status()
        page = response.json()
        content = page.get("content") or []
        jobs.extend(_job(slug, item) for item in content)
        if not content or len(jobs) >= page.get("totalFound", 0):
            return BoardListing(jobs)
    return BoardListing(jobs, complete=False)


async def fetch_details(http: httpx.AsyncClient, job: AtsJob) -> AtsJob:
    response = await http.get(f"{API}/{quote(job.slug, safe='')}/postings/{job.job_id}")
    response.raise_for_status()
    detail = response.json()
    sections = ((detail.get("jobAd") or {}).get("sections")) or {}
    parts: list[str] = []
    for key in _SECTIONS:
        section = sections.get(key) or {}
        body = html_to_text(section.get("text"))
        if body:
            parts.append(f"{section['title']}\n{body}" if section.get("title") else body)
    return dataclasses.replace(
        job,
        description_text="\n\n".join(parts) or job.description_text,
        apply_url=detail.get("applyUrl") or detail.get("postingUrl") or job.apply_url,
        raw=job.raw | {"detail": detail},
    )


def _job(slug: str, item: dict[str, Any]) -> AtsJob:
    place = item.get("location") or {}
    location = place.get("fullLocation") or ", ".join(
        part for part in (place.get("city"), place.get("region"), place.get("country")) if part
    )
    if place.get("remote"):
        workplace = Workplace.REMOTE
    elif place.get("hybrid"):
        workplace = Workplace.HYBRID
    else:
        workplace = Workplace.UNKNOWN
    return AtsJob(
        provider=AtsProvider.SMARTRECRUITERS,
        slug=slug,
        job_id=str(item["id"]),
        title=item["name"].strip(),
        location=location or None,
        workplace=workplace,
        description_text=None,
        apply_url=f"https://jobs.smartrecruiters.com/{quote(slug, safe='')}/{item['id']}",
        posted_at=parse_timestamp(item.get("releasedDate")),
        raw=item,
    )
