from collections.abc import Sequence
from datetime import datetime
from typing import NamedTuple

import structlog
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from teky.db.models import Company
from teky.domain.enums import AtsProvider
from teky.domain.jobs import normalize_company_name
from teky.services.jobs import upsert_company

log = structlog.get_logger()

LIST_SOURCE = "company_list"


class ListedFirm(NamedTuple):
    name: str
    provider: AtsProvider
    slug: str


# Workday entries are boards Teky already polls, copied from real company rows. Greenhouse, Lever
# and Ashby entries were each checked with one public board-API GET. A firm with no verified board
# is left out and never guessed, and the list never goes through name discovery: a wrong guess
# would watch some other company's board.
COMPANY_LISTS: dict[str, tuple[ListedFirm, ...]] = {
    "implementation_partners": (
        ListedFirm("Point B", AtsProvider.LEVER, "pointb"),
        ListedFirm("Accenture", AtsProvider.WORKDAY, "accenture|wd103|AccentureCareers"),
        ListedFirm("PwC", AtsProvider.WORKDAY, "pwc|wd3|US_Experienced_Careers"),
        ListedFirm("Guidehouse", AtsProvider.WORKDAY, "guidehouse|wd1|External"),
        ListedFirm("ICF", AtsProvider.WORKDAY, "icf|wd5|ICFExternal_Career_Site"),
        ListedFirm("Genpact", AtsProvider.WORKDAY, "genpact|wd108|External_Careers"),
        ListedFirm("Unisys", AtsProvider.WORKDAY, "unisys|wd5|External"),
        ListedFirm("Booz Allen", AtsProvider.WORKDAY, "bah|wd1|BAH_Jobs"),
        ListedFirm("Leidos", AtsProvider.WORKDAY, "leidos|wd5|External"),
        ListedFirm(
            "Accenture Federal Services", AtsProvider.GREENHOUSE, "accenturefederalservices"
        ),
        ListedFirm("Spaulding Ridge", AtsProvider.GREENHOUSE, "spauldingridge"),
        ListedFirm("Plative", AtsProvider.GREENHOUSE, "plative"),
    ),
    "swe_ai": (
        ListedFirm("Anthropic", AtsProvider.GREENHOUSE, "anthropic"),
        ListedFirm("Databricks", AtsProvider.GREENHOUSE, "databricks"),
        ListedFirm("Stripe", AtsProvider.GREENHOUSE, "stripe"),
        ListedFirm("Figma", AtsProvider.GREENHOUSE, "figma"),
        ListedFirm("Airbnb", AtsProvider.GREENHOUSE, "airbnb"),
        ListedFirm("Robinhood", AtsProvider.GREENHOUSE, "robinhood"),
        ListedFirm("Discord", AtsProvider.GREENHOUSE, "discord"),
        ListedFirm("Scale AI", AtsProvider.GREENHOUSE, "scaleai"),
        ListedFirm("Cloudflare", AtsProvider.GREENHOUSE, "cloudflare"),
        ListedFirm("Datadog", AtsProvider.GREENHOUSE, "datadog"),
        ListedFirm("MongoDB", AtsProvider.GREENHOUSE, "mongodb"),
        ListedFirm("Twilio", AtsProvider.GREENHOUSE, "twilio"),
        ListedFirm("GitLab", AtsProvider.GREENHOUSE, "gitlab"),
        ListedFirm("Pinterest", AtsProvider.GREENHOUSE, "pinterest"),
        ListedFirm("Reddit", AtsProvider.GREENHOUSE, "reddit"),
        ListedFirm("Coinbase", AtsProvider.GREENHOUSE, "coinbase"),
        ListedFirm("Roblox", AtsProvider.GREENHOUSE, "roblox"),
        ListedFirm("Brex", AtsProvider.GREENHOUSE, "brex"),
        ListedFirm("Samsara", AtsProvider.GREENHOUSE, "samsara"),
        ListedFirm("Asana", AtsProvider.GREENHOUSE, "asana"),
        ListedFirm("Dropbox", AtsProvider.GREENHOUSE, "dropbox"),
        ListedFirm("Lyft", AtsProvider.GREENHOUSE, "lyft"),
        ListedFirm("Instacart", AtsProvider.GREENHOUSE, "instacart"),
        ListedFirm("Duolingo", AtsProvider.GREENHOUSE, "duolingo"),
        ListedFirm("Affirm", AtsProvider.GREENHOUSE, "affirm"),
        ListedFirm("Gusto", AtsProvider.GREENHOUSE, "gusto"),
        ListedFirm("Verkada", AtsProvider.GREENHOUSE, "verkada"),
        ListedFirm("Anduril Industries", AtsProvider.GREENHOUSE, "andurilindustries"),
        ListedFirm("Together AI", AtsProvider.GREENHOUSE, "togetherai"),
        ListedFirm("Vercel", AtsProvider.GREENHOUSE, "vercel"),
        ListedFirm("Nuro", AtsProvider.GREENHOUSE, "nuro"),
        ListedFirm("Waymo", AtsProvider.GREENHOUSE, "waymo"),
        ListedFirm("Palantir", AtsProvider.LEVER, "palantir"),
        ListedFirm("Spotify", AtsProvider.LEVER, "spotify"),
        ListedFirm("OpenAI", AtsProvider.ASHBY, "openai"),
        ListedFirm("Notion", AtsProvider.ASHBY, "notion"),
        ListedFirm("Ramp", AtsProvider.ASHBY, "ramp"),
        ListedFirm("Linear", AtsProvider.ASHBY, "linear"),
        ListedFirm("Cohere", AtsProvider.ASHBY, "cohere"),
        ListedFirm("Perplexity", AtsProvider.ASHBY, "perplexity"),
        ListedFirm("ElevenLabs", AtsProvider.ASHBY, "elevenlabs"),
        ListedFirm("Replit", AtsProvider.ASHBY, "replit"),
        ListedFirm("Modal", AtsProvider.ASHBY, "modal"),
        ListedFirm("Harvey", AtsProvider.ASHBY, "harvey"),
        ListedFirm("Deepgram", AtsProvider.ASHBY, "deepgram"),
    ),
}


def companies_from_lists(names: Sequence[str]) -> list[ListedFirm]:
    out: dict[tuple[AtsProvider, str], ListedFirm] = {}
    for name in names:
        firms = COMPANY_LISTS.get(name)
        if firms is None:
            log.warning("company_list.unknown", list=name)
            continue
        for firm in firms:
            out.setdefault((firm.provider, firm.slug.lower()), firm)
    return list(out.values())


async def sync_company_lists(
    session: AsyncSession,
    firms: Sequence[ListedFirm],
    *,
    keep: Sequence[str],
    max_failures: int,
    now: datetime,
) -> int:
    """Watch the listed firms' boards and unwatch list firms that are no longer listed; returns
    how many firms were newly watched. Makes no HTTP calls."""
    added = 0
    for firm in firms:
        key = normalize_company_name(firm.name)
        # Subsidiaries and staffing agencies can share a Workday board; take the firm's own row.
        company = await session.scalar(
            select(Company)
            .where(
                Company.ats_provider == firm.provider,
                func.lower(Company.ats_slug) == firm.slug.lower(),
            )
            .order_by((Company.normalized_name == key).desc(), Company.id)
            .limit(1)
        )
        if company is None:
            company = await session.scalar(select(Company).where(Company.normalized_name == key))
        # A user, search, discovered or aggregator decision about this company wins.
        if company is not None and company.watch_source not in (None, LIST_SOURCE):
            continue
        # Board polling gave up on this board; re-watching it in the UI resets the failures.
        if (
            company is not None
            and company.watch_source == LIST_SOURCE
            and not company.watched
            and company.board_poll_failures >= max_failures
        ):
            continue
        if company is None:
            company = await upsert_company(session, firm.name)
        if not (company.watched and company.watch_source == LIST_SOURCE):
            added += 1
        company.ats_provider = firm.provider
        company.ats_slug = firm.slug
        company.ats_checked_at = now
        company.watched = True
        company.watch_source = LIST_SOURCE
    # watch_source stays LIST_SOURCE once unwatched, so linking and discovery don't reclaim it
    # and turning the list back on watches it again.
    listed = {(firm.provider, firm.slug.lower()) for firm in firms}
    kept = {normalize_company_name(name) for name in keep}
    stale = await session.scalars(
        select(Company).where(Company.watch_source == LIST_SOURCE, Company.watched.is_(True))
    )
    for company in stale:
        board = (company.ats_provider, (company.ats_slug or "").lower())
        if board not in listed and company.normalized_name not in kept:
            company.watched = False
    return added
