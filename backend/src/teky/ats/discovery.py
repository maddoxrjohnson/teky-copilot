import asyncio
import re
from collections import Counter
from datetime import UTC, datetime, timedelta

import httpx
import structlog
from rapidfuzz import fuzz
from sqlalchemy.ext.asyncio import AsyncSession

from teky.ats.base import Board
from teky.ats.clients import PROBES
from teky.config import Settings
from teky.db.models import Company
from teky.domain.enums import AtsProvider
from teky.domain.jobs import normalize_company_name
from teky.http import RefusedHost, is_blocked_host

log = structlog.get_logger()

Found = tuple[AtsProvider, str]

_SLUG = r"([A-Za-z0-9][A-Za-z0-9_.-]*)"
_EMBEDS: tuple[tuple[AtsProvider, re.Pattern[str]], ...] = (
    (
        AtsProvider.GREENHOUSE,
        re.compile(
            r"(?:boards|job-boards)(?:\.eu)?\.greenhouse\.io/embed/job_board(?:/js)?\?for=" + _SLUG
        ),
    ),
    (
        AtsProvider.GREENHOUSE,
        re.compile(r"(?:boards|job-boards)(?:\.eu)?\.greenhouse\.io/" + _SLUG),
    ),
    (AtsProvider.GREENHOUSE, re.compile(r"boards-api\.greenhouse\.io/v1/boards/" + _SLUG)),
    (AtsProvider.LEVER, re.compile(r"jobs(?:\.eu)?\.lever\.co/" + _SLUG)),
    (AtsProvider.ASHBY, re.compile(r"jobs\.ashbyhq\.com/" + _SLUG)),
    (AtsProvider.ASHBY, re.compile(r"api\.ashbyhq\.com/posting-api/job-board/" + _SLUG)),
    (AtsProvider.SMARTRECRUITERS, re.compile(r"(?:careers|jobs)\.smartrecruiters\.com/" + _SLUG)),
)
_WORKDAY = (
    re.compile(r"([a-z0-9-]+)\.(wd\d+)\.myworkdayjobs\.com/wday/cxs/[a-z0-9-]+/([A-Za-z0-9_-]+)"),
    re.compile(
        r"([a-z0-9-]+)\.(wd\d+)\.myworkdayjobs\.com/(?:[a-z]{2}-[A-Z]{2}/)?(?!wday/)([A-Za-z0-9_-]+)"
    ),
)
# Path segments that show up after an ATS host without naming a board.
_NOT_SLUGS = frozenset({"embed", "js", "api", "v1", "static", "assets", "favicon.ico", "oauth"})
# Too generic on their own to trust a board that merely exists under that name.
_GENERIC_WORDS = frozenset(
    {"the", "general", "american", "national", "united", "global", "first", "new", "data"}
)
_NAME_MATCH = 85
_GUESS_NAME_MATCH = 90


def slug_candidates(company_name: str) -> list[str]:
    words = [w for w in normalize_company_name(company_name).split() if w.isascii()]
    if not words:
        return []
    if len(words) > 1 and words[0] == "the":
        words = words[1:]
    candidates = ["".join(words), "-".join(words)]
    if len(words) > 1 and len(words[0]) >= 4 and words[0] not in _GENERIC_WORDS:
        candidates.append(words[0])
    return list(dict.fromkeys(candidates))


def detect_embedded_ats(text: str) -> Found | None:
    # Boards embedded through JSON config arrive with escaped slashes.
    text = text.replace("\\/", "/")
    hits: Counter[Found] = Counter()
    for provider, pattern in _EMBEDS:
        for match in pattern.findall(text):
            slug = match.rstrip(".")
            if slug.casefold() not in _NOT_SLUGS:
                hits[(provider, slug)] += 1
    for pattern in _WORKDAY:
        for tenant, instance, site in pattern.findall(text):
            hits[(AtsProvider.WORKDAY, f"{tenant}|{instance}|{site}")] += 1
    return hits.most_common(1)[0][0] if hits else None


async def discover_ats(
    http: httpx.AsyncClient,
    company_name: str,
    careers_url: str | None = None,
    *,
    prefer: AtsProvider | None = None,
) -> Found | None:
    if careers_url:
        found = await _from_careers_page(http, careers_url)
        if found is not None:
            return found

    providers = sorted(PROBES, key=lambda p: p is not prefer)
    candidates = slug_candidates(company_name)
    for index, slug in enumerate(candidates):
        # The trailing first-word guess could be anyone's board, so it must name the company.
        needs_name = index >= 2
        boards = await asyncio.gather(*(_probe(http, provider, slug) for provider in providers))
        for board in boards:
            if board is not None and _plausible(board, company_name, needs_name=needs_name):
                return board.provider, board.slug
    return None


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
    found = await discover_ats(http, company.name, company.careers_url, prefer=company.ats_provider)
    record_discovery(company, found, now)
    await session.flush()
    return found


def known_ats(company: Company) -> Found | None:
    if company.ats_provider not in (None, AtsProvider.OTHER) and company.ats_slug:
        return company.ats_provider, company.ats_slug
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
    log.info("ats.discovered", company=company.name, found=found)


async def _from_careers_page(http: httpx.AsyncClient, url: str) -> Found | None:
    try:
        parsed = httpx.URL(url)
        if parsed.scheme not in ("http", "https") or is_blocked_host(parsed.host):
            return None
        response = await http.get(parsed)
        response.raise_for_status()
    except (httpx.HTTPError, httpx.InvalidURL, RefusedHost) as exc:
        log.info("ats.careers_page_failed", url=url, error=str(exc))
        return None
    found = detect_embedded_ats(f"{response.url}\n{response.text}")
    if found is None:
        return None
    provider, slug = found
    if provider not in PROBES:
        return found
    board = await _probe(http, provider, slug)
    return (board.provider, board.slug) if board is not None else None


async def _probe(http: httpx.AsyncClient, provider: AtsProvider, slug: str) -> Board | None:
    try:
        return await PROBES[provider](http, slug)
    # A 200 can still be a bot-challenge page or some other shape than the API's JSON.
    except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError) as exc:
        log.info("ats.probe_failed", provider=provider, slug=slug, error=str(exc))
        return None


def _plausible(board: Board, company_name: str, *, needs_name: bool) -> bool:
    if board.company_name is None:
        return not needs_name
    ours = normalize_company_name(company_name)
    theirs = normalize_company_name(board.company_name)
    if ours.replace(" ", "") == theirs.replace(" ", ""):
        return True
    if needs_name:
        # token_set_ratio scores "contoso" as a perfect match for "contoso analytics", and a
        # first-word guess is exactly where a shorter name belongs to some other company.
        return fuzz.token_sort_ratio(ours, theirs) >= _GUESS_NAME_MATCH
    return fuzz.token_set_ratio(ours, theirs) >= _NAME_MATCH
