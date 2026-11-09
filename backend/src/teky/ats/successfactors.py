import dataclasses
import re
from datetime import UTC, datetime
from html import unescape
from typing import NamedTuple
from urllib.parse import unquote

import httpx
import structlog
from selectolax.lexbor import LexborHTMLParser, LexborNode

from teky.ats.base import AtsJob, Board, html_to_text, search_text, workplace_from_text
from teky.domain.enums import AtsProvider, Workplace
from teky.http import BlockedHostError, RefusedHost, is_blocked_host
from teky.network.fetch import MAX_REDIRECTS, PageFetcher

log = structlog.get_logger()

PAGE_SIZE = 25
# Their search matches loosely, so a keyword brings back most of a board; past this many pages
# the rest are what matched the title least.
MAX_PAGES = 4
MAX_SITEMAP_BYTES = 2_000_000
# SAP's own career hosts (career4.successfactors.com/career?company=...): their robots.txt
# disallows everything, and they are never a customer's own site.
VENDOR_DOMAINS = ("successfactors.com", "successfactors.eu", "sapsf.com", "sapsf.eu")

_HOST = re.compile(r"^(?=.{4,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$")
_JOB_PATH = re.compile(r"/job/([^/?#]+)/(\d+)/")
_SITEMAP_URL = re.compile(r"<url>\s*<loc>([^<]+)</loc>", re.IGNORECASE)
_FEED_ITEM = re.compile(r"<item>(.*?)</item>", re.IGNORECASE | re.DOTALL)
_FEED_FIELD = r"<{0}>\s*(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?\s*</{0}>"
_RESULTS = re.compile(r"Results\s*<b>[^<]*</b>\s*of\s*<b>\s*([\d,.]+)\s*</b>")
# Asked for something it doesn't have, the site lists its newest jobs under this instead.
_NO_RESULTS = "There are currently no open positions matching"
_SLUG_PLACE = re.compile(r"-[A-Z]{2}-\d{5}$")
_WORDS = re.compile(r"[a-z0-9]+")
_HOME_COUNTRIES = frozenset({"US", "USA", "United States"})
_JOBS_SUFFIX = " Jobs"
_JOBS_PREFIX = "Jobs at "


def origin(slug: str) -> str:
    if not _HOST.match(slug) or is_vendor_host(slug) or is_blocked_host(slug):
        raise ValueError(f"successfactors slug must be an employer's career host, got {slug!r}")
    return f"https://{slug}"


def is_vendor_host(host: str) -> bool:
    return any(host == domain or host.endswith(f".{domain}") for domain in VENDOR_DOMAINS)


def site_host(url: str, html: str) -> str | None:
    # A career site on the employer's own domain shows itself only in what its pages load.
    if "rmkcdn.successfactors.com" not in html:
        return None
    if "/platform/js/j2w/" not in html and "j2w.init" not in html:
        return None
    try:
        host = httpx.URL(url).host.lower()
    except httpx.InvalidURL:
        return None
    if not _HOST.match(host) or is_vendor_host(host) or is_blocked_host(host):
        return None
    return host


class Site:
    """One board for the length of a poll: its robots.txt and sitemap are read once."""

    def __init__(self, http: httpx.AsyncClient, slug: str) -> None:
        self.http = http
        self.slug = slug
        self.origin = origin(slug)
        self.robots = PageFetcher(http)
        # False once its search turns out to be drawn by script, with no rows in the page.
        self.searchable = True
        self._sitemap: list[AtsJob] | None = None

    async def get(self, path: str, params: dict[str, str] | None = None) -> httpx.Response:
        url = httpx.URL(f"{self.origin}{path}", params=params)
        # Redirects are followed by hand so every hop is asked about before it's requested.
        for _ in range(MAX_REDIRECTS + 1):
            if is_blocked_host(url.host):
                raise BlockedHostError(url.host)
            if not await self.robots.allowed(url):
                raise RefusedHost(url.host, "robots.txt disallows it")
            response = await self.http.get(url, follow_redirects=False)
            location = response.headers.get("location")
            if not response.is_redirect or not location:
                return response
            url = url.join(location)
            # A job that's gone redirects to an error page (which robots.txt disallows anyway)
            # instead of answering 404.
            if url.path.startswith("/errorpage"):
                return httpx.Response(404, request=response.request)
        raise RefusedHost(url.host, "too many redirects")

    async def sitemap(self) -> list[AtsJob]:
        if self._sitemap is None:
            response = await self.get("/sitemap.xml")
            response.raise_for_status()
            if len(response.content) > MAX_SITEMAP_BYTES:
                raise ValueError(
                    f"successfactors sitemap of {self.slug} is over {MAX_SITEMAP_BYTES} bytes"
                )
            self._sitemap = _sitemap_jobs(self.slug, response.text)
        return self._sitemap

    async def search_page(self, search: str | None, startrow: int) -> httpx.Response:
        params = {"q": search or "", "locationsearch": ""}
        if startrow:
            params["startrow"] = str(startrow)
        return await self.get("/search/", params)


class Search(NamedTuple):
    jobs: list[AtsJob]
    # Pages or sitemap entries were left unread.
    capped: bool


async def probe(http: httpx.AsyncClient, slug: str) -> Board | None:
    response = await Site(http, slug).search_page(None, 0)
    if response.status_code in (404, 410):
        return None
    response.raise_for_status()
    html = response.text
    tree = LexborHTMLParser(html)
    # A host that isn't one answers with some other site's page, or redirects to one.
    if site_host(f"https://{slug}/", html) is None:
        return None
    if not tree.css_first("tr.data-row") and not _drawn_by_script(html):
        return None
    title = tree.css_first("title")
    name = title.text(strip=True) if title else ""
    name = name.removesuffix(_JOBS_SUFFIX).removeprefix(_JOBS_PREFIX).strip()
    return Board(AtsProvider.SUCCESSFACTORS, slug, name or None)


async def fetch_jobs(
    http: httpx.AsyncClient, slug: str, *, search: str | None = None, site: Site | None = None
) -> list[AtsJob]:
    return (await search_jobs(http, slug, search=search, site=site)).jobs


async def search_jobs(
    http: httpx.AsyncClient, slug: str, *, search: str | None = None, site: Site | None = None
) -> Search:
    site = site or Site(http, slug)
    search = search_text(search) or None
    if not site.searchable:
        return await _from_sitemap(site, search)
    jobs: dict[str, AtsJob] = {}
    start = 0
    for page in range(MAX_PAGES):
        response = await site.search_page(search, start)
        response.raise_for_status()
        html = response.text
        # A site that moved to something else must fail its polls, not list nothing forever.
        if page == 0 and site_host(site.origin, html) is None:
            raise ValueError(f"successfactors search of {slug} isn't a SuccessFactors site")
        tree = LexborHTMLParser(html)
        rows = tree.css("tr.data-row")
        if not rows and page == 0 and _drawn_by_script(html):
            site.searchable = False
            return await _from_sitemap(site, search)
        if not rows or tree.css_first("#noresults") is not None or _NO_RESULTS in html:
            return Search(list(jobs.values()), capped=False)
        page_jobs = [job for row in rows if (job := _row_job(slug, row)) is not None]
        for job in page_jobs:
            jobs.setdefault(job.job_id, job)
        start += len(rows)
        if _last_page(html, start, len(rows), search, page_jobs):
            return Search(list(jobs.values()), capped=False)
    return Search(list(jobs.values()), capped=True)


def _last_page(
    html: str, start: int, rows: int, search: str | None, page_jobs: list[AtsJob]
) -> bool:
    total = _total(html)
    # Without a total, a short page is the last one.
    if start >= total if total is not None else rows < PAGE_SIZE:
        return True
    # Results come best match first and the matching is loose, so once a page has no title
    # sharing a word with the search, the pages after it are noise.
    wanted = set(_WORDS.findall((search or "").casefold()))
    return bool(wanted) and not any(
        wanted & set(_WORDS.findall(job.title.casefold())) for job in page_jobs
    )


def _drawn_by_script(html: str) -> bool:
    # Newer sites draw the search with a widget whose data call needs a token the page issues,
    # which Teky doesn't replay; their sitemap still names every job.
    return "rmk-jobs-search" in html


def _total(html: str) -> int | None:
    match = _RESULTS.search(html)
    if match is None:
        return None
    digits = re.sub(r"\D", "", match.group(1))
    return int(digits) if digits else None


async def _from_sitemap(site: Site, search: str | None) -> Search:
    wanted = set(_WORDS.findall((search or "").casefold()))
    jobs = [job for job in await site.sitemap() if wanted <= set(_words(job.raw["url_slug"]))]
    log.info("successfactors.sitemap", slug=site.slug, search=search, jobs=len(jobs))
    limit = PAGE_SIZE * MAX_PAGES
    return Search(jobs[:limit], capped=len(jobs) > limit)


def _sitemap_jobs(slug: str, text: str) -> list[AtsJob]:
    found = [job_from_url(slug, url.strip()) for url in _SITEMAP_URL.findall(text)]
    # Some sites serve a job feed at that address instead of a sitemap, with better titles.
    for item in _FEED_ITEM.findall(text):
        job = job_from_url(slug, _feed_field(item, "link") or "")
        if job is None:
            continue
        place = _feed_field(item, "g:location")
        title = _feed_field(item, "title") or ""
        if place:
            title = title.removesuffix(f"({place})").strip()
        location = _place(place) if place else None
        found.append(
            dataclasses.replace(
                job,
                title=title or job.title,
                location=location,
                workplace=workplace_from_text(location),
            )
        )
    return [job for job in found if job is not None]


def _feed_field(item: str, tag: str) -> str | None:
    match = re.search(_FEED_FIELD.format(re.escape(tag)), item, re.DOTALL)
    return unescape(match.group(1)).strip() if match else None


def job_from_url(slug: str, url: str) -> AtsJob | None:
    # Sitemap entries carry only the address; the title comes from its slug until the job's
    # own page is read.
    match = _JOB_PATH.search(url)
    if match is None:
        return None
    url_slug, job_id = match.groups()
    # "<City>-<Title>-<ST>-<zip>": the city can't be told from the title, so it stays in.
    words = _SLUG_PLACE.sub("", unquote(url_slug)).split("-")
    title = " ".join(word for word in words if word)
    return AtsJob(
        provider=AtsProvider.SUCCESSFACTORS,
        slug=slug,
        # Job ids are only known to be unique within a site, while ats_job_id is global.
        job_id=f"{slug}:{job_id}",
        title=title,
        location=None,
        workplace=workplace_from_text(None),
        description_text=None,
        apply_url=f"{origin(slug)}/job/{url_slug}/{job_id}/",
        posted_at=None,
        raw={"url_slug": url_slug},
    )


def _words(url_slug: str) -> list[str]:
    return _WORDS.findall(unquote(url_slug).casefold())


def _row_job(slug: str, row: LexborNode) -> AtsJob | None:
    link = row.css_first("a.jobTitle-link")
    if link is None:
        return None
    job = job_from_url(slug, link.attributes.get("href") or "")
    if job is None:
        return None
    place = row.css_first("td.colLocation span.jobLocation") or row.css_first("span.jobLocation")
    location = _place(place.text(strip=True)) if place else None
    date = row.css_first("td.colDate span.jobDate") or row.css_first("span.jobDate")
    return dataclasses.replace(
        job,
        title=link.text(strip=True) or job.title,
        location=location,
        workplace=workplace_from_text(location),
        posted_at=_row_date(date.text(strip=True)) if date else None,
    )


def _place(text: str) -> str | None:
    # Rows say "Oak Ridge, TN, US, 37830": city, region, country, then the postal code.
    parts = [part.strip() for part in text.split(",") if part.strip()]
    if len(parts) == 4:
        parts = parts[:3]
    if len(parts) != 3:
        return ", ".join(parts) or None
    return _joined(*parts)


def _joined(city: str | None, region: str | None, country: str | None) -> str | None:
    if country in _HOME_COUNTRIES:
        country = None
    return ", ".join(part for part in (city, region, country) if part) or None


def _row_date(text: str) -> datetime | None:
    try:
        return datetime.strptime(text, "%b %d, %Y").replace(tzinfo=UTC)
    except ValueError:
        return None


def _posted(text: str | None) -> datetime | None:
    # Java's Date.toString(), "Tue Nov 03 08:00:00 UTC 2026".
    try:
        return datetime.strptime(text or "", "%a %b %d %H:%M:%S UTC %Y").replace(tzinfo=UTC)
    except ValueError:
        return None


async def fetch_details(
    http: httpx.AsyncClient, job: AtsJob, *, site: Site | None = None
) -> AtsJob:
    site = site or Site(http, job.slug)
    # The raw path, so an escaped "," in the job's slug stays escaped.
    path = httpx.URL(job.apply_url).raw_path.decode("ascii").partition("?")[0]
    response = await site.get(path)
    response.raise_for_status()
    tree = LexborHTMLParser(response.text)
    posting = tree.css_first('[itemtype$="schema.org/JobPosting"]') or tree.root
    if posting is None:
        return job
    detail = {
        name: _meta(posting, name)
        for name in (
            "datePosted",
            "validThrough",
            "addressLocality",
            "addressRegion",
            "addressCountry",
        )
    }
    heading = posting.css_first('[itemprop="title"]')
    title = heading.text(strip=True) if heading else ""
    # Some sites split the description over several blocks, some of them empty.
    description = "".join(
        node.html or "" for node in posting.css('[itemprop="description"]') if node.text(strip=True)
    )
    location = _joined(detail["addressLocality"], detail["addressRegion"], detail["addressCountry"])
    if not (detail["addressLocality"] or detail["addressRegion"]):
        location = job.location
    workplace = workplace_from_text(location)
    if title or description:
        detail["title"] = title
    else:
        log.info("successfactors.no_job_posting", job_id=job.job_id)
    return dataclasses.replace(
        job,
        title=title or job.title,
        location=location,
        workplace=job.workplace if workplace is Workplace.UNKNOWN else workplace,
        description_text=html_to_text(description) or job.description_text,
        posted_at=_posted(detail["datePosted"]) or job.posted_at,
        raw=job.raw | {"detail": detail},
    )


def _meta(node: LexborNode, name: str) -> str | None:
    found = node.css_first(f'meta[itemprop="{name}"]')
    content = (found.attributes.get("content") or "").strip() if found else ""
    return content or None
