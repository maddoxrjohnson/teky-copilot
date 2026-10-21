import re
from typing import Any

import httpx
import structlog

from teky.domain.jobs import normalize_company_name, normalize_text
from teky.ingest.parsers.common import clean
from teky.network.candidates import ContactCandidate, Source, looks_like_name
from teky.network.links import linkedin_profile_url

log = structlog.get_logger()

BRAVE_URL = "https://api.search.brave.com/res/v1/web/search"
_SITE_SUFFIX = re.compile(
    r"\s*[|·]\s*(?:LinkedIn|The Org|Crunchbase|RocketReach|ZoomInfo).*$", re.I
)
_PARTS = re.compile("\\s+[-\u2013\u2014|\u00b7]\\s+")
_AT = re.compile(r"^(?P<title>.+?)\s+(?:at|@)\s+(?P<company>.+)$", re.I)
_TAGS = re.compile(r"<[^>]+>")


def search_queries(
    company_name: str, *, team: str | None = None, school: str | None = None
) -> list[str]:
    queries = [f'"{company_name}" recruiter', f'"{company_name}" university recruiter']
    if team:
        queries.append(f'"{company_name}" {team} engineering manager')
    if school:
        queries.append(f'"{company_name}" "{school}"')
    return queries


def mentions(text: str, phrase: str) -> bool:
    needle = normalize_text(phrase)
    return bool(needle) and f" {needle} " in f" {normalize_text(text)} "


def parse_result(
    result: dict[str, Any], company_name: str, school: str | None
) -> ContactCandidate | None:
    title = clean(_TAGS.sub("", result.get("title") or ""))
    snippet = clean(_TAGS.sub("", result.get("description") or ""))
    url = result.get("url") or ""
    company = normalize_company_name(company_name)
    parts = _PARTS.split(_SITE_SUFFIX.sub("", title))
    name = parts[0].strip()
    if not looks_like_name(name):
        return None
    role: str | None = None
    names_company = False
    for part in parts[1:]:
        at = _AT.match(part)
        if at and mentions(at["company"], company):
            role, names_company = at["title"], True
        elif normalize_company_name(part) == company:
            names_company = True
        elif role is None:
            role = part
    # Results only count when they tie the person to this company, not to one with a similar name.
    if not names_company and not mentions(snippet, company):
        return None
    return ContactCandidate(
        full_name=name,
        source=Source.WEB_SEARCH,
        confidence=0.6 if names_company else 0.5,
        source_url=url or None,
        title=role.strip() if role else None,
        linkedin_url=linkedin_profile_url(url),
        alumni=bool(school) and mentions(f"{title} {snippet}", school or ""),
    )


async def result_urls(http: httpx.AsyncClient, api_key: str, query: str) -> list[str]:
    """The result URLs for a query. Recorded only: none of them is fetched here."""
    response = await http.get(
        BRAVE_URL,
        params={"q": query, "count": 10},
        headers={"Accept": "application/json", "X-Subscription-Token": api_key},
    )
    response.raise_for_status()
    return [r["url"] for r in response.json().get("web", {}).get("results", []) if r.get("url")]


async def from_web_search(
    http: httpx.AsyncClient,
    api_key: str,
    company_name: str,
    queries: list[str],
    *,
    school: str | None = None,
) -> list[ContactCandidate]:
    found: list[ContactCandidate] = []
    for query in queries:
        try:
            response = await http.get(
                BRAVE_URL,
                params={"q": query, "count": 10},
                headers={"Accept": "application/json", "X-Subscription-Token": api_key},
            )
            response.raise_for_status()
            results = response.json().get("web", {}).get("results", [])
        except (httpx.HTTPError, ValueError) as exc:
            log.info("contacts.search_failed", query=query, error=str(exc))
            continue
        # Result URLs (LinkedIn's included) are recorded as found, never opened.
        for result in results:
            candidate = parse_result(result, company_name, school)
            if candidate is not None:
                found.append(candidate)
    log.info("contacts.web_search", company=company_name, people=len(found))
    return found
