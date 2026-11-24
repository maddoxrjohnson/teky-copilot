from datetime import UTC, datetime, timedelta

import httpx
import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from teky.ats.clients import UNSUPPORTED
from teky.ats.discovery.detection import Found
from teky.ats.discovery.search import DiscoveryDeferred, discover_ats
from teky.config import Settings
from teky.db.models import Company

log = structlog.get_logger()


async def discover_company_ats(
    session: AsyncSession,
    http: httpx.AsyncClient,
    company: Company,
    *,
    settings: Settings,
    now: datetime | None = None,
) -> Found | None:
    now = now or datetime.now(UTC)
    if not discovery_due(company, settings=settings, now=now):
        return known_ats(company)
    try:
        found = await discover_ats(
            http,
            company.name,
            company.careers_url,
            prefer=company.ats_provider,
            domain=company.domain,
            threshold=settings.ats_match_threshold,
        )
    except DiscoveryDeferred:
        # Left unchecked, so the next run looks again instead of waiting out the recheck days.
        return None
    record_discovery(company, found, now)
    await session.flush()
    return found


def known_ats(company: Company) -> Found | None:
    provider = company.ats_provider
    if provider is not None and provider not in UNSUPPORTED and company.ats_slug:
        return provider, company.ats_slug
    return None


def discovery_due(company: Company, *, settings: Settings, now: datetime) -> bool:
    if known_ats(company) is not None:
        return False
    recheck = timedelta(days=settings.ats_recheck_after_days)
    return company.ats_checked_at is None or now - company.ats_checked_at >= recheck


def record_discovery(company: Company, found: Found | None, now: datetime) -> None:
    company.ats_checked_at = now
    if found is not None:
        company.ats_provider, company.ats_slug = found
        # What the user chose, on or off, sticks even when its board is found again.
        if company.watch_source != "user":
            company.watched = True
            company.watch_source = "discovered"
    log.info("ats.discovered", company=company.name, found=found)
