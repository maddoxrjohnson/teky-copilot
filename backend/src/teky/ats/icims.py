import dataclasses
import json
import re
from typing import Any, NamedTuple
from urllib.parse import unquote

import httpx
import structlog
from selectolax.lexbor import LexborHTMLParser, LexborNode

from teky.ats.base import (
    AtsJob,
    Board,
    html_to_text,
    parse_timestamp,
    search_text,
    workplace_from_text,
)
from teky.domain.enums import AtsProvider, Workplace
from teky.http import BlockedHostError, RefusedHost, is_blocked_host
from teky.network.fetch import MAX_REDIRECTS, PageFetcher

log = structlog.get_logger()

PAGE_SIZE = 50
# Searches are narrow; an unsearched big tenant would otherwise run to hundreds of pages.
MAX_PAGES = 5
# CommonSpirit's lists ~6,000 jobs in under 1 MB.
MAX_SITEMAP_BYTES = 2_000_000
# iCIMS's own hosts, which aren't any customer's board.
VENDOR_LABELS = frozenset(
    {
        "www", "cdn", "api", "apis", "assets", "static", "images", "media", "login", "sso",
        "support", "care", "community", "developer", "developers", "status", "blog", "info", "go",
        "ir", "app", "apps", "marketplace", "mail", "email", "provider", "social",
    }
)  # fmt: skip

_CDN = re.compile(r"^cdn\d*$")
_LABEL = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
_JOB_PATH = re.compile(r"/jobs/(\d+)/([^/?#]+)/job\b")
_SITEMAP_ENTRY = re.compile(
    r"<url>\s*<loc>([^<]+)</loc>\s*(?:<lastmod>([^<]+)</lastmod>)?", re.IGNORECASE
)
_WORDS = re.compile(r"[a-z0-9]+")
_LISTINGS_TITLE = "Job Listings at "
_UNAVAILABLE = "UNAVAILABLE"
_HOME_COUNTRIES = frozenset({"US", "USA", "United States"})


def origin(slug: str) -> str:
    if not _LABEL.match(slug) or is_vendor_label(slug):
        raise ValueError(f"icims slug must be a customer's host label, got {slug!r}")
    return f"https://{slug}.icims.com"


def is_vendor_label(label: str) -> bool:
    return label in VENDOR_LABELS or bool(_CDN.match(label))


class Site:
    """One board for the length of a poll: its robots.txt and sitemap are read once."""

    def __init__(self, http: httpx.AsyncClient, slug: str) -> None:
        self.http = http
        self.slug = slug
        self.origin = origin(slug)
        self.robots = PageFetcher(http)
        # False once the tenant's search turns out to send people to its own site.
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
        raise RefusedHost(url.host, "too many redirects")

    async def sitemap(self) -> list[AtsJob]:
        if self._sitemap is None:
            response = await self.get("/sitemap.xml")
            response.raise_for_status()
            if len(response.content) > MAX_SITEMAP_BYTES:
                raise ValueError(f"icims sitemap of {self.slug} is over {MAX_SITEMAP_BYTES} bytes")
            entries = (
                job_from_url(self.slug, url.strip(), lastmod=lastmod or None)
                for url, lastmod in _SITEMAP_ENTRY.findall(response.text)
            )
            self._sitemap = [job for job in entries if job is not None]
        return self._sitemap

    async def search_page(self, search: str | None, page: int) -> httpx.Response:
        params = {"ss": "1"}
        if search:
            params["searchKeyword"] = search
        if page:
            params["pr"] = str(page)
        params["in_iframe"] = "1"
        return await self.get("/jobs/search", params)


class Search(NamedTuple):
    jobs: list[AtsJob]
    # Pages or sitemap entries were left unread.
    capped: bool


async def probe(http: httpx.AsyncClient, slug: str) -> Board | None:
    response = await Site(http, slug).search_page(None, 0)
    # Unknown tenants answer 404 "gone: <host>".
    if response.status_code in (404, 410):
        return None
    response.raise_for_status()
    title = LexborHTMLParser(response.text).css_first("title")
    name = title.text(strip=True) if title else ""
    company = name.removeprefix(_LISTINGS_TITLE) if name.startswith(_LISTINGS_TITLE) else None
    return Board(AtsProvider.ICIMS, slug, company or None)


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
    for page in range(MAX_PAGES):
        response = await site.search_page(search, page)
        response.raise_for_status()
        tree = LexborHTMLParser(response.text)
        rows = tree.css("li.iCIMS_JobCardItem")
        if not rows:
            # Some tenants send their search to their own site and list nothing here, but
            # their sitemap still names every job.
            if page == 0 and not tree.css_first(".iCIMS_SubHeader_Jobs, .iCIMS_JobsTable"):
                site.searchable = False
                return await _from_sitemap(site, search)
            return Search(list(jobs.values()), capped=False)
        for row in rows:
            if (job := _row_job(slug, row)) is not None:
                jobs.setdefault(job.job_id, job)
        if tree.css_first('link[rel="next"]') is None:
            return Search(list(jobs.values()), capped=False)
    return Search(list(jobs.values()), capped=True)


async def _from_sitemap(site: Site, search: str | None) -> Search:
    wanted = set(_WORDS.findall((search or "").casefold()))
    jobs = [job for job in await site.sitemap() if wanted <= set(_words(job.raw["url_slug"]))]
    log.info("icims.sitemap", slug=site.slug, search=search, jobs=len(jobs))
    limit = PAGE_SIZE * MAX_PAGES
    return Search(jobs[:limit], capped=len(jobs) > limit)


def job_from_url(slug: str, url: str, *, lastmod: str | None = None) -> AtsJob | None:
    # Sitemap entries carry only the address; the title comes from its slug until the job's
    # own page is read.
    match = _JOB_PATH.search(url)
    if match is None:
        return None
    job_id, url_slug = match.groups()
    title = " ".join(unquote(word).capitalize() for word in url_slug.split("-") if word)
    return AtsJob(
        provider=AtsProvider.ICIMS,
        slug=slug,
        # iCIMS job ids are only unique within a tenant, while ats_job_id is global.
        job_id=f"{slug}:{job_id}",
        title=title,
        location=None,
        workplace=workplace_from_text(None),
        description_text=None,
        apply_url=f"{origin(slug)}/jobs/{job_id}/{url_slug}/job",
        posted_at=None,
        raw={"url_slug": url_slug, "lastmod": lastmod},
    )


def _words(url_slug: str) -> list[str]:
    return _WORDS.findall(unquote(url_slug).casefold())


def _row_job(slug: str, row: LexborNode) -> AtsJob | None:
    link = row.css_first("div.title a")
    if link is None:
        return None
    job = job_from_url(slug, link.attributes.get("href") or "")
    if job is None:
        return None
    heading = link.css_first("h3")
    title = heading.text(strip=True) if heading else ""
    if not title:
        # The link's title attribute reads "<job id> - <title>".
        title = (link.attributes.get("title") or "").partition(" - ")[2].strip()
    header = row.css_first("div.header.left")
    spans = [
        span
        for span in (header.css("span") if header else [])
        if "sr-only" not in (span.attributes.get("class") or "")
    ]
    location = _place(spans[-1].text(strip=True)) if spans else None
    return dataclasses.replace(
        job, title=title or job.title, location=location, workplace=workplace_from_text(location)
    )


def _place(text: str) -> str | None:
    # Rows say "US-MO-Kansas City": country, region, then the city, which may hold hyphens.
    parts = [part.strip() for part in text.split("-", 2)]
    if len(parts) != 3 or len(parts[0]) != 2:
        return text or None
    country, region, city = parts
    return _joined(city, region, country)


def _joined(city: str | None, region: str | None, country: str | None) -> str | None:
    if country in _HOME_COUNTRIES:
        country = None
    return ", ".join(part for part in (city, region, country) if part) or None


async def fetch_details(
    http: httpx.AsyncClient, job: AtsJob, *, site: Site | None = None
) -> AtsJob:
    site = site or Site(http, job.slug)
    # The raw path, so an escaped "?" or "," in the job's slug stays escaped.
    path = httpx.URL(job.apply_url).raw_path.decode("ascii").partition("?")[0]
    response = await site.get(path, {"in_iframe": "1"})
    response.raise_for_status()
    posting = _job_posting(LexborHTMLParser(response.text))
    if posting is None:
        log.info("icims.no_job_posting", job_id=job.job_id)
        return job
    location = _address(posting) or job.location
    remote = "remote" if posting.get("jobLocationType") == "TELECOMMUTE" else None
    workplace = workplace_from_text(remote, location)
    return dataclasses.replace(
        job,
        title=str(posting.get("title") or "").strip() or job.title,
        location=location,
        workplace=job.workplace if workplace is Workplace.UNKNOWN else workplace,
        description_text=html_to_text(posting.get("description")) or job.description_text,
        posted_at=parse_timestamp(posting.get("datePosted")) or job.posted_at,
        raw=job.raw | {"detail": posting},
    )


def _job_posting(tree: LexborHTMLParser) -> dict[str, Any] | None:
    for script in tree.css('script[type="application/ld+json"]'):
        try:
            data = json.loads(script.text())
        except ValueError:
            continue
        for item in data if isinstance(data, list) else [data]:
            if isinstance(item, dict) and item.get("@type") == "JobPosting":
                return item
    return None


def _address(posting: dict[str, Any]) -> str | None:
    places = posting.get("jobLocation") or []
    if isinstance(places, dict):
        places = [places]
    for place in places:
        address = (place or {}).get("address") or {}
        city, region, country = (
            _known(address.get(key))
            for key in ("addressLocality", "addressRegion", "addressCountry")
        )
        if city or region:
            return _joined(city, region, country)
    return None


def _known(value: object) -> str | None:
    # iCIMS fills address parts a tenant left blank with the word UNAVAILABLE.
    if not isinstance(value, str) or value.strip().upper() == _UNAVAILABLE:
        return None
    return value.strip() or None
