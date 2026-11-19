import html
import re
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

import httpx
import structlog
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from teky.config import Settings, secret_value
from teky.domain.enums import JobSource
from teky.domain.jobs import JobPosting
from teky.ingest.parsers.common import clean
from teky.preferences import Preferences
from teky.services.jobs import upsert_job_from_source

log = structlog.get_logger()

API_URL = "https://api.adzuna.com/v1/api/jobs/{country}/search/{page}"
_TAGS = re.compile(r"<[^>]+>")

# The key is refused or out of allowance, so every later query in the run would be too.
_STOP_STATUSES = frozenset({401, 403, 429})
_RUN_HOURS = 2

type Query = tuple[str, str | None]


def run_number(now: datetime) -> int:
    return int(now.timestamp()) // (_RUN_HOURS * 3600)


def queries(prefs: Preferences, *, limit: int, run: int = 0) -> list[Query]:
    # Adzuna has no remote filter, so remote work is searched for with no place at all.
    places: list[str | None] = list(prefs.locations)
    if prefs.remote_ok or not places:
        places.append(None)
    pairs = [(title, place) for title in prefs.titles for place in places]
    if len(pairs) <= limit:
        return pairs
    # Each run starts where the last left off, so pairs past the cap get their turn.
    start = (run * limit) % len(pairs)
    return [pairs[(start + i) % len(pairs)] for i in range(limit)]


def _text(value: Any) -> str:
    return clean(html.unescape(_TAGS.sub("", value))) if isinstance(value, str) else ""


def _location(value: Any) -> str | None:
    if not isinstance(value, dict):
        return None
    shown = _text(value.get("display_name")) or None
    area = value.get("area")
    if not isinstance(area, list) or not all(isinstance(a, str) for a in area):
        return shown
    # Country, state, county, then town and neighbourhood. display_name is only the last two,
    # so "Capitol, Richmond" lost its state and read as a town called Capitol.
    parts = [_text(a) for a in area]
    if not parts or not all(parts):
        return shown
    if len(parts) < 3:
        return parts[-1]
    state, county = parts[1], parts[2]
    town = parts[3] if len(parts) > 3 else county
    # Under a city that is its own county ("Alexandria City", "New York City") Adzuna lists
    # neighbourhoods and boroughs; "Carson City" is just the town's name.
    city = county.removesuffix(" City")
    if city != county and len(parts) > 3 and town not in (city, county):
        town = city
    return f"{town}, {state}"


def _posting(result: dict[str, Any]) -> JobPosting | None:
    company = _text((result.get("company") or {}).get("display_name"))
    title = _text(result.get("title"))
    redirect = result.get("redirect_url")
    job_id = result.get("id")
    if not (company and title and isinstance(redirect, str) and job_id):
        return None
    created = result.get("created")
    try:
        posted_at = datetime.fromisoformat(created) if isinstance(created, str) else None
    except ValueError:
        posted_at = None
    # redirect_url is Adzuna's own page; Teky keeps it to show, never to fetch.
    return JobPosting(
        company_name=company,
        title=title,
        apply_url=redirect,
        source=JobSource.ADZUNA,
        external_id=str(job_id),
        url=redirect,
        location=_location(result.get("location")),
        description=_text(result.get("description")) or None,
        posted_at=posted_at,
        raw={"via": "adzuna", "category": (result.get("category") or {}).get("label")},
    )


async def search(
    http: httpx.AsyncClient, settings: Settings, *, what: str, where: str | None, page: int = 1
) -> list[JobPosting]:
    app_key = secret_value(settings.adzuna_app_key)
    if settings.adzuna_app_id is None or app_key is None:
        raise ValueError("Adzuna needs both an app id and an app key")
    params: dict[str, str | int] = {
        "app_id": settings.adzuna_app_id,
        "app_key": app_key,
        "what": what,
        "max_days_old": 3,
        "results_per_page": 50,
    }
    if where:
        params["where"] = where
    response = await http.get(
        API_URL.format(country=settings.adzuna_country, page=page), params=params
    )
    response.raise_for_status()
    results = response.json().get("results") or []
    return [p for r in results if isinstance(r, dict) and (p := _posting(r)) is not None]


async def ingest(
    sessionmaker: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    settings: Settings,
    prefs: Preferences,
) -> dict[str, int]:
    """Upsert what each query finds. Linking to the ATS and scoring happen in the next ingest
    run, which picks up every unscored job the same way it does an alert's."""
    planned = queries(
        prefs, limit=settings.adzuna_queries_per_run, run=run_number(datetime.now(UTC))
    )
    return await run_queries(sessionmaker, http, settings, planned)


async def run_queries(
    sessionmaker: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    settings: Settings,
    planned: list[Query],
    *,
    tag: dict[str, str] | None = None,
) -> dict[str, int]:
    """`tag` is added to each posting's raw record, to tell later which queries found it."""
    failed = postings = 0
    for what, where in planned:
        try:
            found = await search(http, settings, what=what, where=where)
        except (httpx.HTTPError, ValueError) as exc:
            # The request URL carries the app key, so only the status goes in the log.
            status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None
            log.warning(
                "adzuna.search_failed",
                what=what,
                where=where,
                status=status,
                error=type(exc).__name__,
            )
            failed += 1
            if status in _STOP_STATUSES:
                break
            continue
        async with sessionmaker() as session, session.begin():
            for posting in found:
                tagged = replace(posting, raw=posting.raw | tag) if tag else posting
                await upsert_job_from_source(session, tagged)
        postings += len(found)
    log.info("adzuna.ingested", queries=len(planned), failed=failed, postings=postings)
    return {"queries": len(planned), "failed": failed, "postings": postings}
