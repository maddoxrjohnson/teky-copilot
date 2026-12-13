import asyncio
import re
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from urllib.parse import urljoin

import httpx
import structlog
from rapidfuzz import fuzz

from teky.ats.base import AtsJob, Board, BoardNotFound
from teky.ats.clients import CLIENTS, SEARCHED, Visits
from teky.ats.discovery.detection import Found, _page_boards, career_links, detect_embedded_ats
from teky.ats.resolver import location_agreement, resolve, same_city
from teky.domain.enums import AtsProvider
from teky.domain.jobs import JobPosting, company_match_key, normalize_company_name
from teky.http import RefusedHost, is_blocked_host, is_workday_rate_limit
from teky.network.brave import SearchDeferred
from teky.network.fetch import PageFetcher

log = structlog.get_logger()


class DiscoveryDeferred(Exception):
    """Nothing was found, but a Workday board on the way could not be read for a rate limit, or
    the web search was refused by its budget or failed, so the company may well have a board: a
    miss to try again later, not to record. search is set when only the web search held it back."""

    def __init__(self, company_name: str, *, search: bool = False) -> None:
        super().__init__(company_name)
        self.search = search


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
    "oraclecloud.com",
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
    # A firm's site often goes by its short name, so its match key and first word are tried too.
    names = _site_names(company_name, words)
    if first := _first_word(words):
        names.append(first)
    names = list(dict.fromkeys(n for n in names if n))
    return [(url, False) for name in names for url in _name_pages(name)]


def _site_names(company_name: str, words: list[str]) -> list[str]:
    return [
        "".join(words),
        "".join(_trimmed(words)),
        "".join(_words(company_match_key(company_name))),
    ]


def _name_pages(name: str) -> list[str]:
    return [
        f"https://www.{name}.com/careers",
        f"https://careers.{name}.com/",
        f"https://www.{name}careers.com/",
    ]


def _first_word(words: list[str]) -> str | None:
    if len(words) > 1 and len(words[0]) >= 4 and words[0] not in _GENERIC_WORDS:
        return words[0]
    return None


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
    visits: Visits | None = None,
) -> Found | None:
    # Given some of the company's postings, a board that lists one of them wins over one that
    # only carries the company's name.
    search = _Search(
        http,
        company_name,
        list(postings)[:_SEARCHED_POSTINGS],
        threshold=threshold,
        fetched={} if fetched is None else fetched,
        visits=visits or Visits(http),
    )
    if careers_url and (found := await search.pages([(careers_url, True)])):
        return found

    # iCIMS hosts are named "careers-acme", "jobs-acme" or anything else, so a bare name is
    # rarely one, a SuccessFactors site is on whatever host the employer chose, a Taleo
    # board's address also needs its career section, and an Oracle host is a random pod code;
    # their boards are found from careers pages instead.
    guessed = [provider for provider, client in CLIENTS.items() if client.guessed]
    providers = sorted(guessed, key=lambda p: p is not prefer)
    # The trailing first-word guess and the variants could be anyone's board, so those must
    # name the company or list one of its postings.
    guesses = [(slug, index < 2) for index, slug in enumerate(slug_candidates(company_name))]
    guesses += [(slug, False) for slug in slug_variants(company_name, domain)]
    for slug, exact in guesses:
        boards = await asyncio.gather(
            *(probe_found(http, (provider, slug), search.visits) for provider in providers)
        )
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
    if search.best is None and (search.workday_refused or search.search_deferred):
        raise DiscoveryDeferred(
            company_name, search=search.search_deferred and not search.workday_refused
        )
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
    visits: Visits
    fetcher: PageFetcher = field(init=False)
    # The likeliest board that names the company without listing any of the postings.
    best: Found | None = None
    _best_score: tuple[float, int] = (-1.0, 0)
    _seen: set[Found] = field(default_factory=set)
    _unreadable: set[Found] = field(default_factory=set)
    # A Workday board was met but not read because of a rate limit.
    workday_refused: bool = False
    # The web search was not made or could not be answered, so it ruled nothing out.
    search_deferred: bool = False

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
        words = _words(self.company_name)
        first = _first_word(words)
        # Another firm's site can go by this one's first word, and its tenant then always
        # starts this name; only the whole name says it's ours, else it has to list a posting.
        weak = set(_name_pages(first) if first else ()) - {
            url for name in _site_names(self.company_name, words) for url in _name_pages(name)
        }
        for url, own in starts:
            async for provider, slug in self._site(url):
                board = await self._probe((provider, slug))
                if provider is AtsProvider.WORKDAY:
                    named = own or (
                        _tenant_is(slug, "".join(words))
                        if url in weak
                        else _tenant_named(slug, self.company_name)
                    )
                else:
                    named = board is not None and (
                        own or _plausible(board, self.company_name, needs_name=True)
                    )
                if board is not None and (found := await self.weigh(board, named=named, own=own)):
                    return found
        return None

    async def searched(self, web_search: WebSearch, posting: JobPosting) -> Found | None:
        try:
            urls = await web_search(ats_search_query(posting.title, self.company_name))
        except SearchDeferred as exc:
            log.info("ats.web_search_deferred", company=self.company_name, error=str(exc))
            self.search_deferred = True
            return None
        except httpx.HTTPError as exc:
            log.info("ats.web_search_failed", company=self.company_name, error=str(exc))
            return None
        found = await self._searched_board(urls)
        # Each search is paid for; this is how its worth gets counted.
        log.info(
            "ats.web_search",
            company=self.company_name,
            results=len(urls),
            linked=f"{found[0]}:{found[1]}" if found else None,
        )
        return found

    async def _searched_board(self, urls: list[str]) -> Found | None:
        for url in urls:
            hit = detect_embedded_ats(url)
            if hit is None:
                continue
            board = await self._probe(hit)
            # A search result could be any company's board: it counts only if it lists the job.
            if board is not None and (found := await self.weigh(board, named=False)):
                return found
        return None

    async def _probe(self, found: Found) -> Board | None:
        return await probe_found(self.http, found, self.visits, on_rate_limit=self._refused)

    def _refused(self) -> None:
        self.workday_refused = True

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
                    self.fetched[key] = await self.visits.jobs(
                        board.provider, board.slug, search=search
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
                    if is_workday_rate_limit(exc):
                        self.workday_refused = True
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


async def probe_found(
    http: httpx.AsyncClient,
    found: Found,
    visits: Visits | None = None,
    *,
    on_rate_limit: Callable[[], None] | None = None,
) -> Board | None:
    provider, slug = found
    try:
        return await (visits or Visits(http)).probe(provider, slug)
    # A 200 can still be a bot-challenge page or some other shape than the API's JSON.
    except (httpx.HTTPError, RefusedHost, ValueError, KeyError, TypeError, AttributeError) as exc:
        if on_rate_limit is not None and is_workday_rate_limit(exc):
            on_rate_limit()
        log.info("ats.probe_failed", provider=provider, slug=slug, error=str(exc))
        return None


def _tenant_is(slug: str, name: str) -> bool:
    return slug.split("|", 1)[0].replace("-", "") == name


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
