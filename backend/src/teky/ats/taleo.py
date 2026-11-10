import dataclasses
import json
import re
from datetime import UTC, datetime
from html import unescape
from typing import Any, NamedTuple
from urllib.parse import unquote

import httpx
import structlog

from teky.ats.base import (
    AtsJob,
    Board,
    BoardNotFound,
    html_to_text,
    parse_timestamp,
    search_text,
    workplace_from_text,
)
from teky.domain.enums import AtsProvider, Workplace
from teky.http import BlockedHostError, RefusedHost, is_blocked_host
from teky.network.fetch import MAX_REDIRECTS, PageFetcher

log = structlog.get_logger()

PAGE_SIZE = 25
# The keyword search reads whole postings, so one word can bring back half a board. Results are
# asked for newest first; past this many pages the rest are older postings.
MAX_PAGES = 4
# Path segments under /careersection/ that aren't a career section: the search API, the sign-in
# and shared assets.
RESERVED_SECTIONS = frozenset({"rest", "iam", "theme", "careersection"})
# Taleo Business Edition (<zone>.tbe.taleo.net) is another product with other pages.
VENDOR_LABELS = frozenset({"www", "tbe"})

_LABEL = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
_SECTION = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_PORTAL = re.compile(r"portalNo\s*:\s*'(\d+)'")
_TITLE = re.compile(r"<title>([^<]*)</title>", re.IGNORECASE)
_VALUES = re.compile(
    r"api\.fillList\(\s*'requisitionDescriptionInterface'\s*,\s*'descRequisition'\s*,"
    r"\s*\[(.*?)\]\s*\)",
    re.DOTALL,
)
_NAMES = re.compile(r"descRequisition\s*:\s*\{.*?_hlid\s*:\s*\[(.*?)\]", re.DOTALL)
_QUOTED = re.compile(r"'([^']*)'")
_ALNUM = re.compile(r"[a-z0-9]+")
_JSON_LD = re.compile(
    r"<script[^>]*application/ld\+json[^>]*>(.*?)</script>", re.DOTALL | re.IGNORECASE
)
# Taleo's own spelling. A live job's page says requisitionDescriptionPage here.
_UNAVAILABLE = 'value="unavaibleRequisitionPage"'
_RICH_TEXT = "!*!"
_FIELD = "reqlistitem."
# Each tenant picks how its dates read; the detail page adds the time.
_DATE_FORMATS = ("%b %d, %Y", "%m/%d/%Y", "%b %d, %Y, %I:%M:%S %p", "%m/%d/%Y, %I:%M:%S %p")
_KEPT_FIELDS = (
    "contestnumber",
    "otherlocations",
    "jobfield",
    "organization",
    "jobschedule",
    "jobtype",
    "jobshift",
    "joblevel",
    "willtravel",
    "postingdate",
)
_HOME_COUNTRIES = frozenset({"US", "USA", "United States"})
# The search answers 500 unless one of these is sent; these are the values it was seen to take.
_SEARCH_HEADERS = {"tz": "GMT-06:00", "tzname": "America/Chicago"}


def slug_for(tenant: str, section: str) -> str | None:
    tenant = tenant.lower()
    if not _LABEL.match(tenant) or tenant in VENDOR_LABELS:
        return None
    if not _SECTION.match(section) or section.lower() in RESERVED_SECTIONS:
        return None
    return f"{tenant}|{section}"


def parse_slug(slug: str) -> tuple[str, str]:
    tenant, _, section = slug.partition("|")
    if slug_for(tenant, section) != slug:
        raise ValueError(f"taleo slug must be <tenant>|<career section>, got {slug!r}")
    return tenant, section


class Site:
    """One board for the length of a poll: its robots.txt and portal number are read once."""

    def __init__(self, http: httpx.AsyncClient, slug: str) -> None:
        self.http = http
        self.slug = slug
        self.tenant, self.section = parse_slug(slug)
        self.origin = f"https://{self.tenant}.taleo.net"
        self.robots = PageFetcher(http)
        self._portal: str | None = None

    async def _ask(self, url: httpx.URL) -> None:
        if is_blocked_host(url.host):
            raise BlockedHostError(url.host)
        if not await self.robots.allowed(url):
            raise RefusedHost(url.host, "robots.txt disallows it")

    async def get(
        self,
        path: str,
        params: dict[str, str] | None = None,
        *,
        headers: dict[str, str] | None = None,
    ) -> httpx.Response:
        url = httpx.URL(f"{self.origin}{path}", params=params)
        for _ in range(MAX_REDIRECTS + 1):
            await self._ask(url)
            response = await self.http.get(url, follow_redirects=False, headers=headers)
            location = response.headers.get("location")
            if not response.is_redirect or not location:
                return response
            target = url.join(location)
            # A page that sends people anywhere else (the employer's own site, a sign-in) has
            # answered already: the redirect is handed back and never followed.
            if target.host != url.host or target.path != url.path:
                return response
            url = target
        raise RefusedHost(url.host, "too many redirects")

    async def section_page(self) -> str | None:
        # A section that doesn't list jobs redirects with a body that doesn't match its
        # content-encoding, which httpx can't read; asked for no encoding, it answers plainly.
        response = await self.get(
            f"/careersection/{self.section}/jobsearch.ftl",
            {"lang": "en"},
            headers={"Accept-Encoding": "identity"},
        )
        if response.is_redirect or response.status_code in (404, 410):
            return None
        response.raise_for_status()
        return response.text

    async def portal(self) -> str:
        # The search is addressed by the section's portal number, which only its page gives.
        if self._portal is None:
            html = await self.section_page()
            number = _PORTAL.search(html) if html else None
            if number is None:
                raise BoardNotFound(f"taleo section {self.slug} doesn't list jobs")
            self._portal = number.group(1)
        return self._portal

    async def search_page(self, search: str | None, page: int) -> httpx.Response:
        url = httpx.URL(
            f"{self.origin}/careersection/rest/jobboard/searchjobs",
            params={"lang": "en", "portal": await self.portal()},
        )
        await self._ask(url)
        body = {
            # The multi-line layout is the tenant's own and can leave the posting date out.
            "multilineEnabled": False,
            "sortingSelection": {"sortBySelectionParam": "1", "ascendingSortingOrder": "false"},
            "fieldData": {"fields": {"KEYWORD": search or ""}, "valid": True},
            "pageNo": page,
        }
        return await self.http.post(url, json=body, headers=_SEARCH_HEADERS, follow_redirects=False)

    def job_url(self, number: str) -> str:
        path = f"{self.origin}/careersection/{self.section}/jobdetail.ftl"
        return str(httpx.URL(path, params={"job": number, "lang": "en"}))


class Search(NamedTuple):
    jobs: list[AtsJob]
    # Pages were left unread.
    capped: bool


async def probe(http: httpx.AsyncClient, slug: str) -> Board | None:
    html = await Site(http, slug).section_page()
    if html is None or _PORTAL.search(html) is None:
        return None
    # The first <title> is always "Job Search"; the second is what the tenant called its site,
    # which is as often a slogan as the company. It counts only when it starts as the tenant
    # does: "Texas Health Resources" for texashealth.
    titles = [unescape(title).strip() for title in _TITLE.findall(html)]
    name = titles[1] if len(titles) > 1 else ""
    tenant = slug.partition("|")[0].replace("-", "")
    named = "".join(_ALNUM.findall(name.casefold())).startswith(tenant)
    return Board(AtsProvider.TALEO, slug, name if named else None)


async def fetch_jobs(
    http: httpx.AsyncClient, slug: str, *, search: str | None = None, site: Site | None = None
) -> list[AtsJob]:
    return (await search_jobs(http, slug, search=search, site=site)).jobs


async def search_jobs(
    http: httpx.AsyncClient, slug: str, *, search: str | None = None, site: Site | None = None
) -> Search:
    site = site or Site(http, slug)
    search = search_text(search) or None
    jobs: dict[str, AtsJob] = {}
    for page in range(1, MAX_PAGES + 1):
        response = await site.search_page(search, page)
        response.raise_for_status()
        data = response.json()
        if not isinstance(data, dict):
            raise ValueError(f"taleo search of {slug} didn't answer with a job list")
        rows = data.get("requisitionList")
        if not isinstance(rows, list) or not rows:
            return Search(list(jobs.values()), capped=False)
        for row in rows:
            if (job := _row_job(site, row)) is not None:
                jobs.setdefault(job.job_id, job)
        total, size = _paging(data)
        # A page past the end repeats the last one instead of coming back empty, so the count
        # decides. Without one, a short page is the last.
        if page * size >= total if total is not None else len(rows) < size:
            return Search(list(jobs.values()), capped=False)
    return Search(list(jobs.values()), capped=True)


def _paging(data: dict[str, Any]) -> tuple[int | None, int]:
    paging = data.get("pagingData")
    if not isinstance(paging, dict):
        return None, PAGE_SIZE
    total, size = paging.get("totalCount"), paging.get("pageSize")
    return (
        total if isinstance(total, int) else None,
        size if isinstance(size, int) and size > 0 else PAGE_SIZE,
    )


def _row_job(site: Site, row: object) -> AtsJob | None:
    if not isinstance(row, dict):
        return None
    job_id = str(row.get("jobId") or "").strip()
    cells = row.get("column")
    columns = [c if isinstance(c, str) else "" for c in cells] if isinstance(cells, list) else []
    # Which column holds what is the tenant's choice; the row says where the title and places
    # are, and the date is whichever other column reads as one.
    linked = row.get("linkedColumn")
    title_at = linked if isinstance(linked, int) else 0
    title = columns[title_at].strip() if 0 <= title_at < len(columns) else ""
    if not job_id or not title:
        return None
    marked = row.get("locationsColumns")
    places_at = [
        i
        for i in (marked if isinstance(marked, list) else [])
        if isinstance(i, int) and 0 <= i < len(columns) and i != title_at
    ]
    places = [place for i in places_at for place in _places(columns[i])]
    others = (c for i, c in enumerate(columns) if i != title_at and i not in places_at)
    location = _place(places[0]) if places else None
    contest_no = str(row.get("contestNo") or "").strip()
    return AtsJob(
        provider=AtsProvider.TALEO,
        slug=site.slug,
        # Taleo job ids are only unique within a tenant, while ats_job_id is global.
        job_id=f"{site.slug}:{job_id}",
        title=title,
        location=location,
        workplace=workplace_from_text(location),
        description_text=None,
        # A job's public address carries its contest number, though its page answers to the
        # id too on the tenants that were tried.
        apply_url=site.job_url(contest_no or job_id),
        other_urls=(site.job_url(job_id),) if contest_no and contest_no != job_id else (),
        posted_at=next((date for c in others if (date := _date(c)) is not None), None),
        raw={"contest_no": contest_no or None, "locations": places},
    )


def _places(cell: str) -> list[str]:
    # The cell is a JSON list written out as text: '["Fort Worth"]'.
    try:
        listed = json.loads(cell)
    except ValueError:
        listed = [cell]
    if not isinstance(listed, list):
        listed = [cell]
    return [place.strip() for place in listed if isinstance(place, str) and place.strip()]


def _place(text: str | None) -> str | None:
    if not text:
        return None
    # Some tenants write "US-Kansas-Wichita": country, region, then the city, which may hold
    # hyphens. Others give only a city, or "Massachusetts-Boston", which can't be told from a
    # hyphenated city and is left as it is.
    parts = [part.strip() for part in text.split("-", 2)]
    if len(parts) != 3 or len(parts[0]) != 2 or not parts[0].isupper():
        return text
    country, region, city = parts
    if country in _HOME_COUNTRIES:
        return ", ".join(part for part in (city, region) if part) or None
    return ", ".join(part for part in (city, region, country) if part) or None


def _date(text: str | None) -> datetime | None:
    # Newer servers put a narrow no-break space before AM/PM.
    text = " ".join((text or "").split())
    for layout in _DATE_FORMATS:
        try:
            return datetime.strptime(text, layout).replace(tzinfo=UTC)
        except ValueError:
            continue
    return None


async def fetch_details(
    http: httpx.AsyncClient, job: AtsJob, *, site: Site | None = None
) -> AtsJob:
    site = site or Site(http, job.slug)
    number = httpx.URL(job.apply_url).params.get("job") or job.job_id.rpartition(":")[2]
    response = await site.get(
        f"/careersection/{site.section}/jobdetail.ftl", {"job": number, "lang": "en"}
    )
    response.raise_for_status()
    html = response.text
    # A job that's closed or unknown still answers 200, with a page saying it's unavailable.
    if _UNAVAILABLE in html:
        httpx.Response(404, request=response.request).raise_for_status()
    fields = _fields(html)
    posting = _job_posting(html)
    description = html_to_text(
        "".join(_rich(fields.get(name)) for name in ("description", "qualification"))
    ) or html_to_text(_text(posting, "description"))
    if not fields and not description:
        log.info("taleo.no_job_posting", job_id=job.job_id)
        return job
    location = _place(fields.get("primarylocation")) or job.location
    workplace = workplace_from_text(location)
    posted = _date(fields.get("postingdate"))
    if posted is None:
        posted = parse_timestamp(_text(posting, "datePosted"))
    return dataclasses.replace(
        job,
        title=(fields.get("title") or "").strip() or job.title,
        location=location,
        workplace=job.workplace if workplace is Workplace.UNKNOWN else workplace,
        description_text=description or job.description_text,
        posted_at=posted or job.posted_at,
        raw=job.raw | {"detail": {name: fields.get(name) for name in _KEPT_FIELDS}},
    )


def _fields(html: str) -> dict[str, str]:
    # The page's visible fields are empty until its script fills them from one list of values;
    # a second list in the same script names each position.
    values, names = _VALUES.search(html), _NAMES.search(html)
    if values is None or names is None:
        return {}
    fields: dict[str, str] = {}
    for name, value in zip(
        _QUOTED.findall(names.group(1)), _QUOTED.findall(values.group(1)), strict=False
    ):
        # Percent-encoded, with "+" meaning itself. Most names come up twice with one value.
        if value and name.startswith(_FIELD):
            fields.setdefault(name.removeprefix(_FIELD), unquote(value))
    return fields


def _rich(value: str | None) -> str:
    return (value or "").removeprefix(_RICH_TEXT)


def _text(posting: dict[str, Any] | None, key: str) -> str | None:
    value = posting.get(key) if posting else None
    return value if isinstance(value, str) else None


def _job_posting(html: str) -> dict[str, Any] | None:
    # Only some tenants publish one.
    for block in _JSON_LD.findall(html):
        try:
            data = json.loads(block)
        except ValueError:
            continue
        if isinstance(data, dict) and data.get("@type") == "JobPosting":
            return data
    return None
