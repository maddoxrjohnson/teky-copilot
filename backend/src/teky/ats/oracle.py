import dataclasses
import re
import unicodedata
from html import unescape
from typing import Any
from urllib.parse import quote

import httpx

from teky.ats.base import (
    HOME_COUNTRIES,
    HOST_LABEL,
    AtsJob,
    Board,
    CareerSite,
    checked_get,
    html_to_text,
    parse_timestamp,
    search_text,
    workplace_from_text,
)
from teky.ats.base import Search as Search  # noqa: PLC0414 (re-exported)
from teky.domain.enums import AtsProvider, Workplace

PAGE_SIZE = 25
# The keyword search reads whole postings, so one word can bring back half a board. Results are
# asked for newest first; past this many pages the rest are older postings.
MAX_PAGES = 4
VENDOR_DOMAIN = ".oraclecloud.com"
# What a site that was never given a name calls itself.
DEFAULT_SITE_NAME = "candidate experience site"
# Tenants name a site for who it's for ("Chubb External", "Chubb Externe"), after their own name.
_AUDIENCE = frozenset(
    {
        "external",
        "externe",
        "extern",
        "externo",
        "externa",
        "internal",
        "interne",
        "career",
        "careers",
        "jobs",
        "karriere",
        "carrière",
        "carrières",
        "carriere",
        "carrieres",
    }
)
_EDGES = re.compile(r"^[\W_]+|[\W_]+$")

_SITE = re.compile(r"[A-Za-z0-9_]{1,32}")
_SITE_NUMBER = re.compile(r"""data-sitenumber\s*=\s*["']([^"']*)["']""")
_BASE = re.compile(r"<base\b[^<>]*>", re.IGNORECASE)
_API_HOST = re.compile(
    r"""data-apibaseurl\s*=\s*["']https://([A-Za-z0-9.-]+)(?::443)?/?["']""", re.IGNORECASE
)
_SITE_NAME = re.compile(r"""<meta\s+property=["']og:site_name["']\s+content=["']([^"']*)["']""")
_LANGUAGE = "en"
_SITES = f"/hcmUI/CandidateExperience/{_LANGUAGE}/sites"
_SITE_PAGE = re.compile(r"/hcmUI/CandidateExperience/([A-Za-z]{2,3}(?:-[A-Za-z0-9]+)*)(/sites/.*)")
_API = "/hcmRestApi/resources/latest"
_KEPT_FIELDS = {
    "category": "Category",
    "job_schedule": "JobSchedule",
    "contract_type": "ContractType",
    "job_function": "JobFunction",
    "legal_employer": "LegalEmployer",
}


def slug_for(host: str, site: str) -> str | None:
    host = host.lower()
    if not host.endswith(VENDOR_DOMAIN):
        return None
    if not all(HOST_LABEL.fullmatch(label) for label in host.split(".")):
        return None
    if not _SITE.fullmatch(site):
        return None
    return f"{host}|{site}"


def parse_slug(slug: str) -> tuple[str, str]:
    host, _, site = slug.partition("|")
    if slug_for(host, site) != slug:
        raise ValueError(f"oracle slug must be <host>|<site>, got {slug!r}")
    return host, site


def page_slug(html: str) -> str | None:
    # An employer's own domain can stand in front of a site, and the site's name can stand in
    # its address where the number goes. The page's <base> names the pod and the number.
    for tag in _BASE.findall(html):
        host, number = _API_HOST.search(tag), _SITE_NUMBER.search(tag)
        if host and number and (slug := slug_for(host.group(1), number.group(1))):
            return slug
    return None


def _elsewhere(
    asked: httpx.URL, response: httpx.Response, target: httpx.URL
) -> httpx.Response | None:
    # A site number the tenant doesn't have is sent to its default site, which is another
    # board: a redirect to any other page is handed back and never followed. A language the
    # site doesn't have is sent to the same page in the one it does, and that is followed, but
    # only from the English address: two languages sending to each other would never end.
    if target.host != asked.host:
        return response
    if target.path == asked.path:
        return None
    here, there = _SITE_PAGE.fullmatch(asked.path), _SITE_PAGE.fullmatch(target.path)
    if here and there and here.group(1) == _LANGUAGE and here.group(2) == there.group(2):
        return None
    return response


class Site(CareerSite):
    """One board for the length of a poll: its robots.txt is read once."""

    on_redirect = staticmethod(_elsewhere)

    def __init__(self, http: httpx.AsyncClient, slug: str) -> None:
        self.host, self.site = parse_slug(slug)
        super().__init__(http, slug, f"https://{self.host}")

    async def site_page(self) -> str | None:
        response = await self.get(f"{_SITES}/{self.site}")
        if response.is_redirect or response.status_code in (404, 410):
            return None
        response.raise_for_status()
        return response.text

    async def _found(self, resource: str, query: str) -> httpx.Response:
        # The finder is one query value whose ";", "," and "=" must arrive as they are, so the
        # query is written out whole: passed as parameters it would be encoded.
        url = httpx.URL(f"{self.origin}{_API}/{resource}?{query}")
        return await checked_get(self.http, self.robots, url, on_redirect=self.on_redirect)

    async def search_page(self, search: str | None, offset: int) -> httpx.Response:
        # Quoted, a keyword may hold a comma.
        words = (search or "").replace('"', "")
        keyword = f"keyword=%22{quote(words, safe='')}%22," if words else ""
        return await self._found(
            "recruitingCEJobRequisitions",
            "onlyData=true&expand=requisitionList.secondaryLocations"
            f"&finder=findReqs;siteNumber={self.site},{keyword}"
            f"limit={PAGE_SIZE},offset={offset},sortBy=POSTING_DATES_DESC",
        )

    async def detail_page(self, number: str) -> httpx.Response:
        return await self._found(
            "recruitingCEJobRequisitionDetails",
            "expand=all&onlyData=true"
            f"&finder=ById;Id=%22{quote(number, safe='')}%22,siteNumber={self.site}",
        )

    def job_url(self, number: str) -> str:
        return f"{self.origin}{_SITES}/{self.site}/job/{number}"


async def probe(http: httpx.AsyncClient, slug: str, *, site: Site | None = None) -> Board | None:
    site = site or Site(http, slug)
    html = await site.site_page()
    if html is None:
        return None
    # The search answers for any site number, so only the page says the site is this one.
    number = _SITE_NUMBER.search(html)
    if number is None:
        return None
    if number.group(1) != site.site:
        # A site's name works in its address where the number goes; the board is the one
        # the page names, when that is on this pod.
        slug = page_slug(html) or ""
        if slug.partition("|")[0] != site.host:
            return None
    named = _SITE_NAME.search(html)
    name = _company(unescape(named.group(1))) if named else ""
    return Board(AtsProvider.ORACLE, slug, name or None)


def _company(site_name: str) -> str:
    if site_name.strip().casefold() == DEFAULT_SITE_NAME:
        return ""
    whole = site_name.split()
    words = list(whole)
    # Punctuation around a word doesn't count: "Acme (External)", "Acme - Careers".
    while words and _bare(words[-1]) in _AUDIENCE | {""}:
        words.pop()
    if len(words) > 1 and _bare(words[0]) in _AUDIENCE and words[1].casefold() in ("at", "@"):
        words = words[2:]
    name = " ".join(words).rstrip(" :,;|/([-\u2013\u2014")
    # "Acme (Global Careers)" would be left as "Acme (Global".
    return name if _balanced(name) else " ".join(whole)


def _bare(word: str) -> str:
    return _EDGES.sub("", unicodedata.normalize("NFC", word)).casefold()


def _balanced(name: str) -> bool:
    return (
        name.count("(") == name.count(")")
        and name.count("[") == name.count("]")
        and name.count('"') % 2 == 0
    )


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
    for page in range(MAX_PAGES):
        offset = page * PAGE_SIZE
        response = await site.search_page(search, offset)
        response.raise_for_status()
        found = _first_item(response.json())
        if found is None:
            raise ValueError(f"oracle search of {slug} didn't answer with a job list")
        # A site number the tenant doesn't have answers with no list at all.
        rows = found.get("requisitionList")
        if not isinstance(rows, list) or not rows:
            return Search(list(jobs.values()), capped=False)
        for row in rows:
            if (job := _row_job(site, row)) is not None:
                jobs.setdefault(job.job_id, job)
        total = found.get("TotalJobsCount")
        # Without a count, a short page is the last.
        if offset + len(rows) >= total if isinstance(total, int) else len(rows) < PAGE_SIZE:
            return Search(list(jobs.values()), capped=False)
    return Search(list(jobs.values()), capped=True)


def _first_item(data: object) -> dict[str, Any] | None:
    # Both endpoints wrap their answer in a list of one: the search, or the job.
    items = data.get("items") if isinstance(data, dict) else None
    if not isinstance(items, list) or not items or not isinstance(items[0], dict):
        return None
    return items[0]


def _row_job(site: Site, row: object) -> AtsJob | None:
    if not isinstance(row, dict):
        return None
    job_id, title = _text(row, "Id"), _text(row, "Title")
    if not job_id or not title:
        return None
    listed = row.get("secondaryLocations")
    others = [
        name
        for place in (listed if isinstance(listed, list) else [])
        if isinstance(place, dict) and (name := _text(place, "Name"))
    ]
    return AtsJob(
        provider=AtsProvider.ORACLE,
        slug=site.slug,
        # Oracle job ids are only unique within a tenant, while ats_job_id is global.
        job_id=f"{site.slug}:{job_id}",
        title=title,
        location=_place(_text(row, "PrimaryLocation")),
        workplace=workplace_from_text(_text(row, "WorkplaceType")),
        description_text=None,
        apply_url=site.job_url(job_id),
        posted_at=parse_timestamp(_text(row, "PostedDate")),
        raw={
            "country": _text(row, "PrimaryLocationCountry"),
            "secondary_locations": others,
            "short_description": _text(row, "ShortDescriptionStr"),
        },
    )


def _text(row: dict[str, Any], key: str) -> str | None:
    value = row.get(key)
    if isinstance(value, int) and not isinstance(value, bool):
        value = str(value)
    return value.strip() or None if isinstance(value, str) else None


def _place(text: str | None) -> str | None:
    if not text:
        return None
    # "Jersey City, NJ, United States"; some tenants give the country alone, which stays.
    parts = [part.strip() for part in text.split(",")]
    if len(parts) > 1 and parts[-1] in HOME_COUNTRIES:
        parts.pop()
    return ", ".join(part for part in parts if part) or None


async def fetch_details(
    http: httpx.AsyncClient, job: AtsJob, *, site: Site | None = None
) -> AtsJob:
    site = site or Site(http, job.slug)
    response = await site.detail_page(job.job_id.rpartition(":")[2])
    response.raise_for_status()
    data = response.json()
    if not isinstance(data, dict) or not isinstance(data.get("items"), list):
        raise ValueError(f"oracle job {job.job_id} didn't answer with its details")
    detail = _first_item(data)
    # A job that's closed or unknown still answers 200, with nothing in it.
    if detail is None:
        httpx.Response(404, request=response.request).raise_for_status()
        return job
    # The employer's own boilerplate (CorporateDescriptionStr) is left out.
    description = html_to_text(
        "".join(
            detail.get(name) or ""
            for name in (
                "ExternalDescriptionStr",
                "ExternalResponsibilitiesStr",
                "ExternalQualificationsStr",
            )
            if isinstance(detail.get(name), str)
        )
    )
    workplace = workplace_from_text(_text(detail, "WorkplaceType"))
    fields = detail.get("requisitionFlexFields")
    kept: dict[str, Any] = {name: _text(detail, key) for name, key in _KEPT_FIELDS.items()}
    kept["flex_fields"] = {
        prompt: _text(field, "Value")
        for field in (fields if isinstance(fields, list) else [])
        if isinstance(field, dict) and (prompt := _text(field, "Prompt"))
    }
    return dataclasses.replace(
        job,
        title=_text(detail, "Title") or job.title,
        location=_place(_text(detail, "PrimaryLocation")) or job.location,
        workplace=job.workplace if workplace is Workplace.UNKNOWN else workplace,
        description_text=description or job.description_text,
        # Some tenants leave the date out of the detail.
        posted_at=parse_timestamp(_text(detail, "ExternalPostedStartDate")) or job.posted_at,
        raw=job.raw | {"detail": kept},
    )
