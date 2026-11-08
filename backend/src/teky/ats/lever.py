from typing import Any
from urllib.parse import quote

import httpx

from teky.ats.base import (
    AtsJob,
    Board,
    BoardNotFound,
    html_to_text,
    parse_timestamp,
    workplace_from_text,
)
from teky.domain.enums import AtsProvider, Workplace

# Lever keeps EU customers on a separate host with the same API; a board lives on exactly one.
HOSTS = ("https://api.lever.co", "https://api.eu.lever.co")

_WORKPLACES = {"remote": Workplace.REMOTE, "hybrid": Workplace.HYBRID, "on-site": Workplace.ONSITE}


async def probe(http: httpx.AsyncClient, slug: str) -> Board | None:
    if await _get(http, slug, {"mode": "json", "limit": "1"}) is None:
        return None
    return Board(AtsProvider.LEVER, slug)


async def fetch_jobs(http: httpx.AsyncClient, slug: str) -> list[AtsJob]:
    postings = await _get(http, slug, {"mode": "json"})
    return [_job(slug, item) for item in postings or []]


async def fetch_board(http: httpx.AsyncClient, slug: str) -> list[AtsJob]:
    # Unlike fetch_jobs, a board that is gone from both hosts isn't an empty board.
    postings = await _get(http, slug, {"mode": "json"})
    if postings is None:
        raise BoardNotFound(f"no Lever board named {slug}")
    return [_job(slug, item) for item in postings]


async def _get(
    http: httpx.AsyncClient, slug: str, params: dict[str, str]
) -> list[dict[str, Any]] | None:
    for host in HOSTS:
        response = await http.get(f"{host}/v0/postings/{quote(slug, safe='')}", params=params)
        if response.status_code == 404:
            continue
        response.raise_for_status()
        postings: list[dict[str, Any]] = response.json()
        return postings
    return None


def _job(slug: str, item: dict[str, Any]) -> AtsJob:
    categories = item.get("categories") or {}
    location = categories.get("location") or None
    workplace = _WORKPLACES.get(item.get("workplaceType") or "") or workplace_from_text(location)
    return AtsJob(
        provider=AtsProvider.LEVER,
        slug=slug,
        job_id=item["id"],
        title=item["text"].strip(),
        location=location,
        workplace=workplace,
        description_text=_description(item),
        apply_url=item.get("applyUrl") or item["hostedUrl"],
        posted_at=parse_timestamp(item.get("createdAt")),
        raw=item,
    )


def _description(item: dict[str, Any]) -> str | None:
    parts = [item.get("descriptionPlain") or html_to_text(item.get("description"))]
    for section in item.get("lists") or []:
        parts.append(section.get("text"))
        parts.append(html_to_text(section.get("content")))
    parts.append(item.get("additionalPlain") or html_to_text(item.get("additional")))
    text = "\n\n".join(p.strip() for p in parts if p and p.strip())
    return text or None
