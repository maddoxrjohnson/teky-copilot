from collections.abc import Sequence
from urllib.parse import urlparse

import httpx
import structlog
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from teky.ats.discovery import detect_embedded_ats, discover_company_ats
from teky.config import Settings
from teky.db.models import Company
from teky.domain.jobs import normalize_company_name
from teky.http import RefusedHost
from teky.services.jobs import upsert_company

log = structlog.get_logger()

# Host labels that say what the page is, not whose it is.
_SITE_PREFIXES = frozenset({"www", "careers", "jobs", "career", "apply", "work"})
_TWO_PART_SUFFIXES = frozenset({"co", "com", "org", "net", "gov", "ac"})


def name_from_url(url: str) -> str:
    """A company name for a careers URL given without one."""
    found = detect_embedded_ats(url)
    if found is not None:
        slug = found[1].split("|", 1)[0]
        return slug.replace("-", " ").replace("_", " ").title()
    host = (urlparse(url if "//" in url else f"https://{url}").hostname or url).lower()
    labels = [label for label in host.split(".") if label]
    while len(labels) > 2 and labels[0] in _SITE_PREFIXES:
        labels.pop(0)
    # Drop the TLD, and the "co" of co.uk.
    if len(labels) > 2 and labels[-2] in _TWO_PART_SUFFIXES:
        labels = labels[:-2]
    elif len(labels) > 1:
        labels = labels[:-1]
    return labels[-1].replace("-", " ").title() if labels else host


async def watch_company(
    session: AsyncSession,
    http: httpx.AsyncClient,
    settings: Settings,
    *,
    name: str | None,
    careers_url: str | None,
) -> Company:
    """Watch a company by name or careers page, and look for its board right away."""
    if name is None and careers_url is None:
        raise ValueError("a company name or careers URL is needed")
    company = await upsert_company(session, name or name_from_url(careers_url or ""))
    if careers_url is not None:
        company.careers_url = careers_url
    # Asking for a company is a decision of its own: it stays watched even with no board yet,
    # and a board that was given up on gets a fresh start.
    company.watched = True
    company.watch_source = "user"
    company.board_poll_failures = 0
    company.board_poll_error = None
    # Look now, not after the usual wait between misses.
    company.ats_checked_at = None
    await discover_company_ats(session, http, company, settings=settings)
    return company


async def sync_preference_companies(
    session: AsyncSession, http: httpx.AsyncClient, settings: Settings, entries: Sequence[str]
) -> int:
    """Watch the companies named in preferences that aren't known yet; returns how many."""
    added = 0
    for entry in dict.fromkeys(e.strip() for e in entries if e.strip()):
        is_url = entry.lower().startswith("http")
        name = name_from_url(entry) if is_url else entry
        known = await session.scalar(
            select(Company.id).where(Company.normalized_name == normalize_company_name(name))
        )
        # Anything already on file, watched or not, is left as the user last set it.
        if known is not None:
            continue
        try:
            await watch_company(
                session,
                http,
                settings,
                name=None if is_url else entry,
                careers_url=entry if is_url else None,
            )
        except (httpx.HTTPError, RefusedHost) as exc:
            log.warning("watchlist.sync_failed", entry=entry, error=str(exc))
            continue
        added += 1
    return added
