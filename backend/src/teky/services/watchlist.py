import re
from collections.abc import Sequence
from datetime import UTC, datetime
from time import monotonic
from urllib.parse import urlparse

import httpx
import structlog
from sqlalchemy import ColumnElement, and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from teky.ats.base import Board
from teky.ats.board_search import find_boards
from teky.ats.discovery import (
    Found,
    detect_embedded_ats,
    discover_company_ats,
    probe_found,
    record_discovery,
)
from teky.config import Settings
from teky.db.models import Company
from teky.domain.enums import AtsProvider
from teky.domain.jobs import normalize_company_name
from teky.network.brave import BraveBudget
from teky.preferences import Preferences
from teky.services.company_lists import LIST_SOURCE
from teky.services.jobs import upsert_company

log = structlog.get_logger()

# Host labels that say what the page is, not whose it is.
_SITE_PREFIXES = frozenset({"www", "careers", "jobs", "career", "apply", "work"})
_TWO_PART_SUFFIXES = frozenset({"co", "com", "org", "net", "gov", "ac"})
# Hosted career pages belong to the vendor's customer, named by the first path segment or by
# the subdomain ("careers-acme.icims.com"), not to the vendor.
_PATH_VENDORS = (
    "greenhouse.io",
    "lever.co",
    "ashbyhq.com",
    "smartrecruiters.com",
    "workable.com",
    "jobvite.com",
)
_SUBDOMAIN_VENDORS = ("bamboohr.com", "icims.com", "taleo.net", "myworkdayjobs.com")
_VENDOR_PREFIX = re.compile(r"^(?:careers?|jobs?)-")
# SuccessFactors keeps the customer in the query: career5.successfactors.com/career?company=acme.
_QUERY_VENDORS = ("successfactors.com", "successfactors.eu")
_MAX_NAME = 300
_MAX_URL = 2000


def _words(slug: str) -> str:
    return slug.replace("-", " ").replace("_", " ").title()


def _vendor_customer(url: httpx.URL) -> str | None:
    host = url.host.lower()

    def on(domains: tuple[str, ...]) -> bool:
        return any(host == d or host.endswith(f".{d}") for d in domains)

    if on(_PATH_VENDORS):
        segment = next((p for p in url.path.split("/") if p), "")
        return segment or None
    if on(_SUBDOMAIN_VENDORS):
        label = _VENDOR_PREFIX.sub("", host.split(".")[0])
        return label if label not in _SITE_PREFIXES else None
    if on(_QUERY_VENDORS):
        return url.params.get("company") or None
    return None


def name_from_url(url: str) -> str:
    """A company name for a careers URL given without one."""
    found = detect_embedded_ats(url)
    # An iCIMS slug is the whole host label, "careers-acme"; the vendor rule below trims it.
    if found is not None and found[0] is not AtsProvider.ICIMS:
        return _words(found[1].split("|", 1)[0])
    host = (urlparse(url if "//" in url else f"https://{url}").hostname or url).lower()
    try:
        customer = _vendor_customer(httpx.URL(url if "//" in url else f"https://{url}"))
    except httpx.InvalidURL:
        customer = None
    if customer is not None:
        return _words(customer)
    labels = [label for label in host.split(".") if label]
    while len(labels) > 2 and labels[0] in _SITE_PREFIXES:
        labels.pop(0)
    # Drop the TLD, and the "co" of co.uk.
    if len(labels) > 2 and labels[-2] in _TWO_PART_SUFFIXES:
        labels = labels[:-2]
    elif len(labels) > 1:
        labels = labels[:-1]
    return labels[-1].replace("-", " ").title() if labels else host


def _name_for(careers_url: str, board: Board | None) -> str:
    # An Oracle host is a random pod code, so only the site itself can say whose it is.
    if board is not None and board.provider is AtsProvider.ORACLE and board.company_name:
        return board.company_name.strip()[:_MAX_NAME]
    return name_from_url(careers_url)


def _on_board(found: Found) -> ColumnElement[bool]:
    return and_(Company.ats_provider == found[0], func.lower(Company.ats_slug) == found[1].lower())


def _on_page(careers_url: str, found: Found | None) -> ColumnElement[bool]:
    same_url = Company.careers_url == careers_url
    if found is None:
        return same_url
    return or_(same_url, _on_board(found))


async def _holder(
    session: AsyncSession, careers_url: str, found: Found | None, board: Board | None
) -> Company | None:
    """The company already on this board or careers page, so a URL given without a name
    doesn't make a second one."""
    wanted = _name_for(careers_url, board)
    key = normalize_company_name(wanted)
    order: list[ColumnElement[bool]] = [Company.normalized_name != key]
    if found is not None:
        # The company on the board itself comes before one that only shares the address.
        order.append(_on_board(found).is_not(True))
    holder = await session.scalar(
        select(Company)
        .where(_on_page(careers_url, found))
        .order_by(*order, Company.created_at, Company.id)
        .limit(1)
    )
    if holder is None:
        return None
    # A name made from the address was only ever a stand-in for the one the site gives.
    stand_in = normalize_company_name(name_from_url(careers_url))
    if holder.normalized_name == stand_in and key != stand_in:
        taken = await session.scalar(select(Company.id).where(Company.normalized_name == key))
        if taken is None:
            holder.name, holder.normalized_name = wanted, key
            await session.flush()
    return holder


async def _free_name(session: AsyncSession, careers_url: str, found: Found, board: Board) -> str:
    """The name for a board no company holds yet."""
    wanted = _name_for(careers_url, board)
    if wanted == name_from_url(careers_url):
        return wanted
    # Many sites call themselves the same thing ("Careers"), so a company with a working site
    # of its own is someone else. One on another ATS, or whose site keeps failing, has more
    # likely moved here.
    elsewhere = await session.scalar(
        select(Company.id).where(
            Company.normalized_name == normalize_company_name(wanted),
            Company.ats_provider == found[0],
            Company.ats_slug.is_not(None),
            Company.board_poll_failures == 0,
            Company.board_poll_error.is_(None),
        )
    )
    if elsewhere is None:
        return wanted
    tail = f" ({found[1].replace('|', ' ')})"
    return wanted[: _MAX_NAME - len(tail)] + tail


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
    found = detect_embedded_ats(careers_url) if careers_url is not None else None
    # The address may name a board that's gone, and a Taleo section may send its search to a
    # sign-in or the employer's own site; it is then only somewhere to start looking.
    board = await probe_found(http, found) if found is not None else None
    # The board says which one it is; the address may have used the site's name for it.
    found = (board.provider, board.slug) if board is not None else None
    company = None
    if name is None and careers_url is not None:
        company = await _holder(session, careers_url, found, board)
    if company is None:
        if name is None and found is not None and board is not None:
            name = await _free_name(session, careers_url or "", found, board)
        company = await upsert_company(session, name or name_from_url(careers_url or ""))
    # A board that kept failing may be gone or renamed; look for it again instead of trusting it.
    failing = company.board_poll_failures > 0 or company.board_poll_error is not None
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
    old = company.ats_provider, company.ats_slug
    if failing:
        company.ats_provider = company.ats_slug = None
    if careers_url is not None:
        await _board_from_careers_page(session, http, settings, company, found)
    else:
        await discover_company_ats(session, http, company, settings=settings)
    # One flaky poll can make a good board look failing; with nothing better found, keep it.
    if company.ats_slug is None:
        company.ats_provider, company.ats_slug = old
    return company


async def _board_from_careers_page(
    session: AsyncSession,
    http: httpx.AsyncClient,
    settings: Settings,
    company: Company,
    found: Found | None,
) -> None:
    """The page the user pointed at beats whatever board was on file; the caller keeps the old one
    when none is found."""
    if found is not None:
        record_discovery(company, found, datetime.now(UTC))
        await session.flush()
        return
    company.ats_provider = company.ats_slug = None
    await discover_company_ats(session, http, company, settings=settings)


async def sync_preference_companies(
    session: AsyncSession,
    http: httpx.AsyncClient,
    settings: Settings,
    entries: Sequence[str],
    *,
    deadline: float | None = None,
) -> int:
    """Watch the companies named in preferences that nobody has decided on; returns how many."""
    added = 0
    for entry in dict.fromkeys(e.strip() for e in entries if e.strip()):
        if deadline is not None and monotonic() >= deadline:
            log.warning("watchlist.sync_out_of_time", entry=entry)
            break
        is_url = "://" in entry
        name = name_from_url(entry) if is_url else entry
        if len(name) > _MAX_NAME or len(entry) > _MAX_URL:
            log.warning("watchlist.sync_skipped_too_long", entry=entry[:80])
            continue
        known = await session.scalar(
            select(Company).where(Company.normalized_name == normalize_company_name(name))
        )
        if is_url and (known is None or known.watch_source in (None, LIST_SOURCE)):
            # A board can give the company a name its address doesn't.
            decided = await session.scalar(
                select(Company)
                .where(
                    _on_page(entry, detect_embedded_ats(entry)),
                    Company.watch_source.is_not(None),
                    Company.watch_source != LIST_SOURCE,
                )
                .limit(1)
            )
            known = decided or known
        # A watch source means the user, or Teky, already decided about this company. A company
        # only met through an alert email has none, and is exactly what a preference entry adds;
        # so is one a company list put there, which the entry then makes the user's own.
        if known is not None and known.watch_source not in (None, LIST_SOURCE):
            continue
        # One bad entry must not undo the rest, so each gets its own savepoint.
        try:
            async with session.begin_nested():
                await watch_company(
                    session,
                    http,
                    settings,
                    name=None if is_url else entry,
                    careers_url=entry if is_url else None,
                )
        except Exception as exc:
            log.warning("watchlist.sync_failed", entry=entry[:80], error=str(exc)[:200])
            continue
        added += 1
    return added


async def known_boards(session: AsyncSession) -> list[Found]:
    rows = await session.execute(
        select(Company.ats_provider, Company.ats_slug).where(
            Company.ats_provider.is_not(None), Company.ats_slug.is_not(None)
        )
    )
    return [(provider, slug) for provider, slug in rows.tuples() if provider and slug]


async def watch_searched_boards(
    session: AsyncSession,
    boards: Sequence[Board],
    *,
    now: datetime | None = None,
    max_new: int | None = None,
) -> int:
    """Watch the companies behind boards a search found; returns how many were added."""
    now = now or datetime.now(UTC)
    added = 0
    for board in boards:
        if max_new is not None and added >= max_new:
            break
        has_board = await session.scalar(
            select(Company.id).where(
                Company.ats_provider == board.provider,
                func.lower(Company.ats_slug) == board.slug.lower(),
            )
        )
        if has_board is not None:
            continue
        tenant = board.slug.split("|", 1)[0]
        if board.provider is AtsProvider.ICIMS:
            tenant = _VENDOR_PREFIX.sub("", tenant)
        elif board.provider is AtsProvider.ORACLE:
            # An Oracle host is a random pod code, never the employer: a board that doesn't
            # say whose it is has no name to be watched under.
            tenant = ""
        name = (board.company_name or _words(tenant)).strip()[:_MAX_NAME]
        if not name:
            continue
        known = await session.scalar(
            select(Company).where(Company.normalized_name == normalize_company_name(name))
        )
        # A watch source means someone already decided about this company, unwatching included;
        # and a board on file, or a different ATS seen in its postings, is never swapped for one a
        # search turned up under the same name.
        if known is not None and (
            known.watch_source is not None
            or known.ats_slug is not None
            or known.ats_provider not in (None, board.provider)
        ):
            continue
        company = known or await upsert_company(session, name)
        company.ats_provider, company.ats_slug = board.provider, board.slug
        company.ats_checked_at = now
        company.watched = True
        company.watch_source = "search"
        await session.flush()
        added += 1
    log.info("watchlist.searched_boards", found=len(boards), added=added)
    return added


async def search_for_boards(
    sessionmaker: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    settings: Settings,
    prefs: Preferences,
    *,
    budget: BraveBudget | None,
    deadline: float,
) -> dict[str, int]:
    # A remote search shouldn't be narrowed to one city.
    location = prefs.locations[0] if prefs.locations and not prefs.remote_ok else None
    async with sessionmaker() as session:
        known = await known_boards(session)
    boards = await find_boards(
        http,
        settings,
        prefs.titles,
        limit=settings.board_search_queries_per_week,
        budget=budget,
        location=location,
        known=known,
        deadline=deadline,
        # Weeks counted from a Monday, the day the search runs, so a late run keeps its own turn.
        turn=(datetime.now(UTC).toordinal() - 1) // 7,
    )
    async with sessionmaker() as session, session.begin():
        added = await watch_searched_boards(
            session, boards, max_new=settings.board_search_max_new_per_week
        )
    return {"found": len(boards), "added": added}
