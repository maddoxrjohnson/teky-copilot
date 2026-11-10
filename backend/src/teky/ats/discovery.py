import asyncio
import re
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from urllib.parse import unquote, urljoin

import httpx
import structlog
from rapidfuzz import fuzz
from selectolax.lexbor import LexborHTMLParser
from sqlalchemy.ext.asyncio import AsyncSession

from teky.ats import icims, successfactors, taleo, workday
from teky.ats.base import AtsJob, Board, BoardNotFound
from teky.ats.clients import PROBES, SEARCHED, UNSUPPORTED, fetch_jobs
from teky.ats.resolver import location_agreement, resolve, same_city
from teky.config import Settings
from teky.db.models import Company
from teky.domain.enums import AtsProvider
from teky.domain.jobs import JobPosting, normalize_company_name
from teky.http import RefusedHost, is_blocked_host
from teky.network.fetch import PageFetcher

log = structlog.get_logger()

Found = tuple[AtsProvider, str]
# A board's listings by (provider, slug, search), shared with whoever resolves against it next.
BoardJobs = dict[tuple[AtsProvider, str, str | None], list[AtsJob]]
# A web search: the result URLs for a query. Only the URLs are used; none of them is opened.
WebSearch = Callable[[str], Awaitable[list[str]]]
ATS_SITES = (
    "greenhouse.io",
    "lever.co",
    "ashbyhq.com",
    "smartrecruiters.com",
    "myworkdayjobs.com",
    "icims.com",
    "taleo.net",
)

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
# Each iCIMS customer has its own host, like careers-acme.icims.com. Only job links count: its
# pages also load from cdn02.icims.com and the like, more often than they link to jobs.
_ICIMS = re.compile(
    r"(?<![A-Za-z0-9-])([A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)\.icims\.com/jobs\b"
)
# A Taleo career section is <tenant>.taleo.net/careersection/<section>/<page>.ftl. The host
# alone is the staff side, and other paths under /careersection/ are its API and sign-in.
_TALEO = re.compile(
    r"(?<![A-Za-z0-9.-])([A-Za-z0-9-]+)\.taleo\.net/careersection/([A-Za-z0-9_-]+)/[a-z]+\.ftl\b",
    re.IGNORECASE,
)
_WORKDAY_SITE = re.compile(
    r"(wd\d+)\.myworkdaysite\.com/(?:[a-z]{2}-[A-Z]{2}/)?recruiting/([a-z0-9-]+)/([A-Za-z0-9_-]+)"
)
# Path segments that show up after an ATS host without naming a board.
_NOT_SLUGS = frozenset(
    {"embed", "js", "api", "v1", "static", "assets", "favicon.ico", "oauth", "login"}
)
# Too generic on their own to trust a board that merely exists under that name.
_GENERIC_WORDS = frozenset(
    {"the", "general", "american", "national", "united", "global", "first", "new", "data"}
)
# Words a company's name carries that its board's address often leaves out.
_NAME_TAILS = frozenset(
    {
        "technologies", "technology", "tech", "group", "solutions", "services", "company",
        "holdings", "international", "incorporated", "pc", "lp", "llp", "partners", "systems",
    }
)  # fmt: skip
_NAME_MATCH = 85
_GUESS_NAME_MATCH = 90
_CAREER_LINK = re.compile(r"\b(search|jobs?|careers?|openings|positions|opportunities)\b", re.I)
_SEARCH_LINK = re.compile(r"search|results|all jobs|openings", re.I)
_PHENOM = re.compile(r"phenompeople|phenom-?cdn|\bphApp\b")
_FOLLOWED_LINKS = 3
_SEARCHED_POSTINGS = 3


def slug_candidates(company_name: str) -> list[str]:
    words = _words(company_name)
    if not words:
        return []
    candidates = ["".join(words), "-".join(words)]
    if len(words) > 1 and len(words[0]) >= 4 and words[0] not in _GENERIC_WORDS:
        candidates.append(words[0])
    return list(dict.fromkeys(candidates))


# Weaker guesses than slug_candidates: the company's domain, or its name without a tail like
# "Group". A board found under one has to show that it belongs to the company.
def slug_variants(company_name: str, domain: str | None = None) -> list[str]:
    words = _words(company_name)
    variants: list[str] = []
    if domain:
        label = domain.lower().removeprefix("www.").split(".")[0]
        variants += [label, label.replace("-", "")]
    trimmed = _trimmed(words)
    if trimmed != words:
        variants += ["".join(trimmed), "-".join(trimmed)]
    taken = set(slug_candidates(company_name))
    return [v for v in dict.fromkeys(variants) if v and v not in taken]


def _trimmed(words: list[str]) -> list[str]:
    trimmed = list(words)
    while len(trimmed) > 1 and trimmed[-1] in _NAME_TAILS:
        trimmed.pop()
    return trimmed


def _words(company_name: str) -> list[str]:
    words = [w for w in normalize_company_name(company_name).split() if w.isascii()]
    if len(words) > 1 and words[0] == "the":
        words = words[1:]
    return words


def ats_search_query(title: str, company_name: str) -> str:
    sites = " OR ".join(f"site:{site}" for site in ATS_SITES)
    return f'"{title.replace(chr(34), "")}" "{company_name.replace(chr(34), "")}" ({sites})'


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
            if site.casefold() not in _NOT_SLUGS:
                hits[(AtsProvider.WORKDAY, f"{tenant}|{instance}|{site}")] += 1
    for instance, tenant, site in _WORKDAY_SITE.findall(text):
        hits[(AtsProvider.WORKDAY, f"{tenant}|{instance}|{site}")] += 1
    for label in _ICIMS.findall(text):
        if not icims.is_vendor_label(label.casefold()):
            hits[(AtsProvider.ICIMS, label.casefold())] += 1
    if "taleo.net" in text:
        # Employers often link only to the sign-in, which carries the section's address
        # percent-encoded in its query.
        for tenant, section in _TALEO.findall(unquote(text)):
            if slug := taleo.slug_for(tenant, section):
                hits[(AtsProvider.TALEO, slug)] += 1
    return hits.most_common(1)[0][0] if hits else None


def detect_page_ats(url: str, html: str) -> Found | None:
    rmk, embedded = _page_boards(url, html)
    return rmk or embedded


def _page_boards(url: str, html: str) -> tuple[Found | None, Found | None]:
    # A SuccessFactors career site is on the employer's own host, so the page that was read is
    # the board; nothing in its text names it.
    host = successfactors.site_host(url, html)
    rmk = (AtsProvider.SUCCESSFACTORS, host) if host else None
    return rmk, detect_embedded_ats(f"{url}\n{html}")


# Links on the same site that may lead to the listings, job searches first.
def career_links(html: str, base_url: str) -> list[str]:
    base = httpx.URL(base_url)
    site = ".".join(base.host.split(".")[-2:])
    ranked: list[tuple[int, str]] = []
    for anchor in LexborHTMLParser(html).css("a[href]"):
        text = " ".join(anchor.text(deep=True).split())
        try:
            url = httpx.URL(urljoin(base_url, anchor.attributes.get("href") or ""))
        except httpx.InvalidURL:
            continue
        if url.scheme not in ("http", "https") or is_blocked_host(url.host):
            continue
        if url.host != site and not url.host.endswith(f".{site}"):
            continue
        if not (_CAREER_LINK.search(text) or _CAREER_LINK.search(url.path.replace("-", " "))):
            continue
        rank = 0 if _SEARCH_LINK.search(f"{text} {url.path}") else 1
        ranked.append((rank, str(url.copy_with(fragment=None))))
    ranked.sort(key=lambda pair: pair[0])
    here = base_url.rstrip("/")
    return [u for u in dict.fromkeys(u for _, u in ranked) if u.rstrip("/") != here]


# Where the company's careers site may be, each with whether it's surely theirs.
def careers_pages(company_name: str, domain: str | None) -> list[tuple[str, bool]]:
    if domain:
        domain = domain.lower().removeprefix("www.")
        return [
            (url, True)
            for url in (
                f"https://www.{domain}/careers",
                f"https://careers.{domain}/",
                f"https://jobs.{domain}/",
            )
        ]
    words = _words(company_name)
    if not words:
        return []
    # A name doesn't say which .com is the company's, so what these lead to has to prove it.
    names = dict.fromkeys(["".join(words), "".join(_trimmed(words))])
    return [
        (url, False)
        for name in names
        for url in (
            f"https://www.{name}.com/careers",
            f"https://careers.{name}.com/",
            f"https://www.{name}careers.com/",
        )
    ]


async def discover_ats(
    http: httpx.AsyncClient,
    company_name: str,
    careers_url: str | None = None,
    *,
    prefer: AtsProvider | None = None,
    domain: str | None = None,
    postings: Sequence[JobPosting] = (),
    threshold: float | None = None,
    fetched: BoardJobs | None = None,
    web_search: WebSearch | None = None,
) -> Found | None:
    # Given some of the company's postings, a board that lists one of them wins over one that
    # only carries the company's name.
    search = _Search(
        http,
        company_name,
        list(postings)[:_SEARCHED_POSTINGS],
        threshold=threshold,
        fetched={} if fetched is None else fetched,
    )
    if careers_url and (found := await search.pages([(careers_url, True)])):
        return found

    # iCIMS hosts are named "careers-acme", "jobs-acme" or anything else, so a bare name is
    # rarely one, a SuccessFactors site is on whatever host the employer chose, and a Taleo
    # board's address also needs its career section; their boards are found from careers pages
    # instead.
    unguessed = (AtsProvider.ICIMS, AtsProvider.SUCCESSFACTORS, AtsProvider.TALEO)
    guessed = [p for p in PROBES if p not in unguessed]
    providers = sorted(guessed, key=lambda p: p is not prefer)
    # The trailing first-word guess and the variants could be anyone's board, so those must
    # name the company or list one of its postings.
    guesses = [(slug, index < 2) for index, slug in enumerate(slug_candidates(company_name))]
    guesses += [(slug, False) for slug in slug_variants(company_name, domain)]
    for slug, exact in guesses:
        boards = await asyncio.gather(*(_probe(http, provider, slug) for provider in providers))
        for board in boards:
            if board is None:
                continue
            named = _plausible(board, company_name, needs_name=not exact)
            if found := await search.weigh(board, named=named, exact=exact):
                return found

    # Careers pages are slower and messier than the board APIs, so they come last. A site
    # guessed from the name alone could be anyone's, and without a posting there's no telling.
    pages = careers_pages(company_name, domain)
    if not search.postings:
        pages = [(url, own) for url, own in pages if own]
    if found := await search.pages(pages):
        return found
    # Last, and only with a posting to look for: the job's own title on the ATS sites, for the
    # boards no guess or careers page leads to.
    if (
        web_search is not None
        and search.postings
        and (found := await search.searched(web_search, search.postings[0]))
    ):
        return found
    if search.best is not None:
        log.info("ats.board_without_posting", company=company_name, board=search.best)
    return search.best


@dataclass
class _Search:
    http: httpx.AsyncClient
    company_name: str
    postings: list[JobPosting]
    threshold: float | None
    fetched: BoardJobs
    fetcher: PageFetcher = field(init=False)
    # The likeliest board that names the company without listing any of the postings.
    best: Found | None = None
    _best_score: tuple[float, int] = (-1.0, 0)
    _seen: set[Found] = field(default_factory=set)
    _unreadable: set[Found] = field(default_factory=set)

    def __post_init__(self) -> None:
        self.fetcher = PageFetcher(self.http)

    async def weigh(
        self, board: Board, *, named: bool, exact: bool = False, own: bool = False
    ) -> Found | None:
        found = (board.provider, board.slug)
        if found in self._seen:
            return None
        self._seen.add(found)
        # The company's own careers site settles it, whatever it lists today.
        if own or not self.postings:
            return found if named else None
        jobs = await self._jobs(board)
        if self._lists_a_posting(jobs, near=not named):
            return found
        # The board under the company's exact name, hiring in a posting's city, is surely theirs;
        # searching on would only cost more requests.
        if named and exact and self._hires_nearby(jobs):
            return found
        # A full listing that's empty can't be the board of a company that's hiring. A searched
        # board only came back empty for these titles, and one that failed to load could list
        # anything, so neither is ruled out.
        if named and (jobs or board.provider in SEARCHED or found in self._unreadable):
            # Two companies can share a name; the board hiring where the postings are wins.
            score = (self._place_score(jobs), len(jobs))
            if score > self._best_score:
                self.best, self._best_score = found, score
        return None

    async def pages(self, starts: Sequence[tuple[str, bool]]) -> Found | None:
        for url, own in starts:
            async for provider, slug in self._site(url):
                if provider is AtsProvider.WORKDAY:
                    board = await _probe_workday(self.http, slug)
                    named = own or _tenant_named(slug, self.company_name)
                else:
                    board = await _probe(self.http, provider, slug)
                    named = board is not None and (
                        own or _plausible(board, self.company_name, needs_name=True)
                    )
                if board is not None and (found := await self.weigh(board, named=named, own=own)):
                    return found
        return None

    async def searched(self, web_search: WebSearch, posting: JobPosting) -> Found | None:
        try:
            urls = await web_search(ats_search_query(posting.title, self.company_name))
        except httpx.HTTPError as exc:
            log.info("ats.web_search_failed", company=self.company_name, error=str(exc))
            return None
        for url in urls:
            hit = detect_embedded_ats(url)
            if hit is None:
                continue
            provider, slug = hit
            if provider is AtsProvider.WORKDAY:
                board = await _probe_workday(self.http, slug)
            else:
                board = await _probe(self.http, provider, slug)
            # A search result could be any company's board: it counts only if it lists the job.
            if board is not None and (found := await self.weigh(board, named=False)):
                return found
        return None

    # Boards the page leads to, likeliest first. Only the ones the caller asks for past are
    # fetched, so a page that merely looks like a SuccessFactors site is read on.
    async def _site(self, url: str) -> AsyncIterator[Found]:
        try:
            if is_blocked_host(httpx.URL(url).host):
                return
        except httpx.InvalidURL:
            return
        response = await self.fetcher.get(url)
        if response is None:
            return
        rmk, embedded = _page_boards(str(response.url), response.text)
        if rmk:
            yield rmk
        if embedded:
            yield embedded
            return
        # A careers landing page often links to the board only from its job search.
        links = career_links(response.text, str(response.url))
        if _PHENOM.search(response.text):
            # Phenom sites draw their search with script, but list each job's apply link in
            # the search page's data, at <locale>/search-results.
            links.insert(0, urljoin(str(response.url).rstrip("/") + "/", "search-results"))
        for link in links[:_FOLLOWED_LINKS]:
            page = await self.fetcher.get(link)
            if page is None:
                continue
            rmk, embedded = _page_boards(str(page.url), page.text)
            if rmk:
                yield rmk
            if embedded:
                yield embedded
                return

    async def _jobs(self, board: Board) -> list[AtsJob]:
        searches: list[str | None] = [None]
        if board.provider in SEARCHED:
            searches = [p.title for p in self.postings]
        jobs: list[AtsJob] = []
        for search in searches:
            key = (board.provider, board.slug, search)
            if key not in self.fetched:
                try:
                    self.fetched[key] = await fetch_jobs(
                        self.http, board.provider, board.slug, search=search
                    )
                except (
                    httpx.HTTPError,
                    RefusedHost,
                    BoardNotFound,
                    ValueError,
                    KeyError,
                    TypeError,
                ) as exc:
                    # Not cached: the cache is shared across companies, and a failure read back
                    # from it would look like an empty board.
                    log.info("ats.board_unreadable", board=board.slug, error=str(exc))
                    self._unreadable.add((board.provider, board.slug))
                    continue
            jobs += self.fetched[key]
        return jobs

    def _lists_a_posting(self, jobs: list[AtsJob], *, near: bool) -> bool:
        for posting in self.postings:
            match = resolve(posting, jobs, threshold=self.threshold).job
            if match is None:
                continue
            if not near:
                return True
            # "Software Engineer" is on half the boards there are, and plenty of them hire
            # remote or somewhere in the same state, so a board that doesn't carry the
            # company's name has to list it in the same city.
            if same_city(posting.location, posting.workplace, match.location, match.workplace):
                return True
        return False

    def _hires_nearby(self, jobs: list[AtsJob]) -> bool:
        return any(
            same_city(p.location, p.workplace, j.location, j.workplace)
            for p in self.postings
            for j in jobs
        )

    def _place_score(self, jobs: list[AtsJob]) -> float:
        return max(
            (
                location_agreement(p.location, p.workplace, j.location, j.workplace)[0]
                for p in self.postings
                for j in jobs
            ),
            default=0.0,
        )


async def discover_company_ats(
    session: AsyncSession,
    http: httpx.AsyncClient,
    company: Company,
    *,
    settings: Settings,
    now: datetime | None = None,
    postings: Sequence[JobPosting] = (),
) -> Found | None:
    now = now or datetime.now(UTC)
    if not discovery_due(company, settings=settings, now=now):
        return known_ats(company)
    found = await discover_ats(
        http,
        company.name,
        company.careers_url,
        prefer=company.ats_provider,
        domain=company.domain,
        postings=postings,
        threshold=settings.ats_match_threshold,
    )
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


async def _probe(http: httpx.AsyncClient, provider: AtsProvider, slug: str) -> Board | None:
    try:
        return await PROBES[provider](http, slug)
    # A 200 can still be a bot-challenge page or some other shape than the API's JSON.
    except (httpx.HTTPError, RefusedHost, ValueError, KeyError, TypeError, AttributeError) as exc:
        log.info("ats.probe_failed", provider=provider, slug=slug, error=str(exc))
        return None


async def _probe_workday(http: httpx.AsyncClient, slug: str) -> Board | None:
    try:
        return await workday.probe(http, slug)
    except (httpx.HTTPError, RefusedHost, ValueError, KeyError, TypeError, AttributeError) as exc:
        log.info("ats.probe_failed", provider=AtsProvider.WORKDAY, slug=slug, error=str(exc))
        return None


async def probe_found(http: httpx.AsyncClient, found: Found) -> Board | None:
    provider, slug = found
    if provider is AtsProvider.WORKDAY:
        return await _probe_workday(http, slug)
    return await _probe(http, provider, slug)


def _tenant_named(slug: str, company_name: str) -> bool:
    tenant = slug.split("|", 1)[0].replace("-", "")
    name = "".join(_words(company_name))
    # Tenants are often the start of the name: "thermofisher" for Thermo Fisher Scientific.
    # Not a trimmed variant, though: "aes" is another company than The AES Group.
    return tenant == name or (len(tenant) >= 5 and name.startswith(tenant))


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
