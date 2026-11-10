import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from html import unescape
from html.parser import HTMLParser
from typing import Any, NamedTuple
from urllib.parse import unquote

import httpx
import structlog

from teky.domain.enums import AtsProvider, Workplace
from teky.http import BlockedHostError, RefusedHost, is_blocked_host
from teky.network.fetch import MAX_REDIRECTS, PageFetcher

log = structlog.get_logger()


@dataclass(frozen=True, slots=True, kw_only=True)
class AtsJob:
    provider: AtsProvider
    slug: str
    job_id: str
    title: str
    location: str | None
    workplace: Workplace
    description_text: str | None
    apply_url: str
    posted_at: datetime | None
    raw: dict[str, Any] = field(default_factory=dict)
    # Other addresses the same job answers at, for boards that know a job by two numbers.
    other_urls: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class Board:
    provider: AtsProvider
    slug: str
    # Only some providers say whose board it is; discovery leans on it when they do.
    company_name: str | None = None


@dataclass(frozen=True, slots=True)
class BoardListing:
    jobs: list[AtsJob]
    # False when the client stopped before the end of the board, so a missing job proves nothing.
    complete: bool = True


class BoardNotFound(Exception):
    pass


class Search(NamedTuple):
    jobs: list[AtsJob]
    # Pages or sitemap entries were left unread.
    capped: bool


# Given the address asked, its redirect and where that points: the response to stop with, or
# None to follow it.
OnRedirect = Callable[[httpx.URL, httpx.Response, httpx.URL], httpx.Response | None]


_BLOCK_TAGS = frozenset(
    {"p", "div", "br", "ul", "ol", "tr", "section", "h1", "h2", "h3", "h4", "h5", "h6"}
)
_SKIP_TAGS = frozenset({"script", "style"})
_BLANK_RUNS = re.compile(r"\n{3,}")
_ASIDES = re.compile(r"\([^)]*\)|\[[^\]]*\]")
HOST_LABEL = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
WORDS = re.compile(r"[a-z0-9]+")
HOME_COUNTRIES = frozenset({"US", "USA", "United States"})


class _TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skipping = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in _SKIP_TAGS:
            self._skipping += 1
        elif tag == "li":
            self.parts.append("\n- ")
        elif tag in _BLOCK_TAGS:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in _SKIP_TAGS:
            self._skipping = max(self._skipping - 1, 0)
        elif tag in _BLOCK_TAGS or tag == "li":
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self._skipping:
            self.parts.append(data)


def html_to_text(markup: str | None) -> str | None:
    if not markup:
        return None
    # Greenhouse double-encodes: the JSON holds "&lt;p&gt;", so the tags only appear once
    # unescaped. Unescaping plain HTML first is harmless apart from literal "&lt;" in prose.
    if "<" not in markup and "&lt;" in markup:
        markup = unescape(markup)
    parser = _TextExtractor()
    parser.feed(markup)
    parser.close()
    lines = (" ".join(line.split()) for line in "".join(parser.parts).splitlines())
    text = _BLANK_RUNS.sub("\n\n", "\n".join(lines)).strip()
    return text or None


def workplace_from_text(*values: str | None) -> Workplace:
    text = " ".join(v for v in values if v).casefold()
    if "hybrid" in text:
        return Workplace.HYBRID
    if "remote" in text:
        return Workplace.REMOTE
    if "on-site" in text or "onsite" in text or "on site" in text or "in office" in text:
        return Workplace.ONSITE
    return Workplace.UNKNOWN


def parse_timestamp(value: str | float | None) -> datetime | None:
    if value is None or value == "":
        return None
    if isinstance(value, int | float):
        # Lever sends epoch milliseconds.
        return datetime.fromtimestamp(value / 1000, UTC)
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def search_text(title: str | None) -> str:
    # Board searches match every word, so the stack in "Engineer (React, GCP, Node)" that alerts
    # add, and the ATS's own title may not have, would hide the posting.
    return " ".join(_ASIDES.sub(" ", title or "").split())


def slug_words(url_slug: str) -> list[str]:
    return WORDS.findall(unquote(url_slug).casefold())


def joined_place(city: str | None, region: str | None, country: str | None) -> str | None:
    if country in HOME_COUNTRIES:
        country = None
    return ", ".join(part for part in (city, region, country) if part) or None


async def check_url(robots: PageFetcher, url: httpx.URL) -> None:
    if is_blocked_host(url.host):
        raise BlockedHostError(url.host)
    if not await robots.allowed(url):
        raise RefusedHost(url.host, "robots.txt disallows it")


async def checked_get(
    http: httpx.AsyncClient,
    robots: PageFetcher,
    url: httpx.URL,
    *,
    headers: dict[str, str] | None = None,
    on_redirect: OnRedirect | None = None,
) -> httpx.Response:
    # Redirects are followed by hand so every hop is asked about before it's requested.
    for _ in range(MAX_REDIRECTS + 1):
        await check_url(robots, url)
        response = await http.get(url, follow_redirects=False, headers=headers)
        location = response.headers.get("location")
        if not response.is_redirect or not location:
            return response
        target = url.join(location)
        if on_redirect is not None:
            stopped = on_redirect(url, response, target)
            if stopped is not None:
                return stopped
        url = target
    raise RefusedHost(url.host, "too many redirects")


class CareerSite:
    """One board for the length of a poll: its robots.txt is read once."""

    on_redirect: OnRedirect | None = None

    def __init__(self, http: httpx.AsyncClient, slug: str, origin: str) -> None:
        self.http = http
        self.slug = slug
        self.origin = origin
        self.robots = PageFetcher(http)

    async def get(
        self,
        path: str,
        params: dict[str, str] | None = None,
        *,
        headers: dict[str, str] | None = None,
    ) -> httpx.Response:
        url = httpx.URL(f"{self.origin}{path}", params=params)
        return await checked_get(
            self.http, self.robots, url, headers=headers, on_redirect=self.on_redirect
        )


class SitemapSite(CareerSite):
    """A career site whose sitemap lists its jobs; it too is read once."""

    provider: AtsProvider

    def __init__(self, http: httpx.AsyncClient, slug: str, origin: str) -> None:
        super().__init__(http, slug, origin)
        self._sitemap: list[AtsJob] | None = None

    def max_sitemap_bytes(self) -> int:
        raise NotImplementedError

    def sitemap_jobs(self, xml: str) -> list[AtsJob]:
        raise NotImplementedError

    async def sitemap(self) -> list[AtsJob]:
        if self._sitemap is None:
            response = await self.get("/sitemap.xml")
            response.raise_for_status()
            cap = self.max_sitemap_bytes()
            if len(response.content) > cap:
                raise ValueError(f"{self.provider} sitemap of {self.slug} is over {cap} bytes")
            self._sitemap = self.sitemap_jobs(response.text)
        return self._sitemap


async def search_sitemap(
    site: SitemapSite, search: str | None, *, limit: int, event: str
) -> Search:
    wanted = set(WORDS.findall((search or "").casefold()))
    jobs = [job for job in await site.sitemap() if wanted <= set(slug_words(job.raw["url_slug"]))]
    log.info(event, slug=site.slug, search=search, jobs=len(jobs))
    return Search(jobs[:limit], capped=len(jobs) > limit)
