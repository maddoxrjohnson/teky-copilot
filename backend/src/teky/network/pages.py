import re
from collections import defaultdict
from urllib.parse import urljoin

import httpx
import structlog
from pydantic import BaseModel
from selectolax.lexbor import LexborHTMLParser, LexborNode

from teky.domain.jobs import normalize_text
from teky.ingest.parsers.common import clean, text_lines
from teky.llm.base import LLM, LLMError
from teky.llm.untrusted import UNTRUSTED_NOTE, untrusted
from teky.network.candidates import ContactCandidate, Source, looks_like_name
from teky.network.fetch import PageFetcher
from teky.network.links import email_from_mailto, github_login_from_url, linkedin_profile_url

log = structlog.get_logger()

PEOPLE_PATHS = ("/team", "/about", "/people", "/company", "/leadership", "/about-us", "/our-team")
_PEOPLE_SEGMENT = re.compile(
    r"^(?:team|our-team|meet-the-team|people|about|about-us|company|leadership|who-we-are"
    r"|management|founders)$",
    re.IGNORECASE,
)
_NAME_NODES = "h2, h3, h4, h5, h6, strong, b, [class*=name], [class*=Name]"
_CARD_DEPTH = 4
_MAX_TITLE = 120
_NOT_TITLES = re.compile(
    r"^(?:linkedin|twitter|x|github|email|bio|read (?:bio|more)|view profile)$"
)
MAX_LLM_CHARS = 12_000

SYSTEM = f"""\
You read the text of a company web page and list the people it introduces as working there,
with the job title the page gives each one. Copy names and titles exactly as written. Leave the
title null when the page gives none. Never guess or add anyone the page doesn't name; customers,
quoted authors and investors aren't employees.

{UNTRUSTED_NOTE}"""


class PagePerson(BaseModel):
    name: str
    title: str | None = None


class PagePeople(BaseModel):
    people: list[PagePerson]


def on_site(host: str, domain: str) -> bool:
    host = host.lower().rstrip(".")
    return host == domain or host.endswith(f".{domain}")


def people_page_links(html: str, base_url: str, domain: str) -> list[str]:
    tree = LexborHTMLParser(html)
    found: list[str] = []
    for anchor in tree.css("a[href]"):
        try:
            url = httpx.URL(urljoin(base_url, anchor.attributes.get("href") or ""))
        except httpx.InvalidURL:
            continue
        # Only the company's own site: a "people" link to LinkedIn or anywhere else is not
        # followed, whatever it is called.
        if url.scheme not in ("http", "https") or not on_site(url.host, domain):
            continue
        segments = [s for s in url.path.split("/") if s]
        if 1 <= len(segments) <= 2 and any(_PEOPLE_SEGMENT.match(s) for s in segments):
            found.append(str(url.copy_with(query=None, fragment=None)))
    return list(dict.fromkeys(found))


def parse_people_cards(html: str, url: str) -> list[ContactCandidate]:
    """People shown as repeated cards: a name-like heading with a title next to it."""
    tree = LexborHTMLParser(html)
    name_nodes = [n for n in tree.css(_NAME_NODES) if looks_like_name(clean(n.text(deep=True)))]
    name_ids = {n.mem_id for n in name_nodes}
    groups: defaultdict[tuple[str, str, str], list[ContactCandidate]] = defaultdict(list)
    seen: set[int] = set()
    for node in name_nodes:
        if node.mem_id in seen:
            continue
        card = _card(node, name_ids)
        if card is None:
            continue
        # Nested matches (a <strong> inside an <h3>) describe the same person.
        for inner in card.traverse():
            if inner.mem_id in name_ids:
                seen.add(inner.mem_id)
        name = clean(node.text(deep=True))
        candidate = ContactCandidate(
            full_name=name,
            source=Source.TEAM_PAGE,
            confidence=0.85,
            source_url=url,
            title=_title_after(text_lines(card), name),
        )
        _read_links(card, candidate)
        signature = (card.tag or "", card.attributes.get("class") or "", node.tag or "")
        groups[signature].append(candidate)
    # One name-like heading on a page is as likely to be a product or a quote as a person.
    return [c for group in groups.values() if len(group) >= 2 for c in group]


def _card(node: LexborNode, name_ids: set[int]) -> LexborNode | None:
    own = {n.mem_id for n in node.traverse()} | _ancestor_ids(node)
    card = node
    for _ in range(_CARD_DEPTH):
        parent = card.parent
        if parent is None or parent.tag in ("body", "html"):
            return None
        # Climbed into the grid holding everyone else's cards without finding a title.
        if any(n.mem_id in name_ids and n.mem_id not in own for n in parent.traverse()):
            return None
        card = parent
        if len(text_lines(card)) >= 2:
            return card
    return None


def _ancestor_ids(node: LexborNode) -> set[int]:
    ids = set()
    parent = node.parent
    while parent is not None:
        ids.add(parent.mem_id)
        parent = parent.parent
    return ids


def _title_after(lines: list[str], name: str) -> str | None:
    try:
        start = lines.index(name) + 1
    except ValueError:
        return None
    for line in lines[start:]:
        if _NOT_TITLES.match(line.casefold()):
            continue
        return line if len(line) <= _MAX_TITLE and not looks_like_name(line) else None
    return None


def _read_links(card: LexborNode, candidate: ContactCandidate) -> None:
    for anchor in card.css("a[href]"):
        href = anchor.attributes.get("href") or ""
        candidate.linkedin_url = candidate.linkedin_url or linkedin_profile_url(href)
        candidate.github_login = candidate.github_login or github_login_from_url(href)
        candidate.email = candidate.email or email_from_mailto(href)


def page_text(html: str) -> str:
    tree = LexborHTMLParser(html)
    root = tree.body or tree.root
    return "\n".join(text_lines(root)) if root is not None else ""


async def extract_with_llm(llm: LLM, model: str, html: str, url: str) -> list[ContactCandidate]:
    text = page_text(html)[:MAX_LLM_CHARS]
    if not text:
        return []
    result = await llm.structured(
        system=SYSTEM,
        messages=[
            {"role": "user", "content": f"URL: {url}\n\n{untrusted(text, source='web page')}"}
        ],
        schema=PagePeople,
        model=model,
        cache_system=True,
    )
    haystack = normalize_text(text)
    found = []
    for person in result.people:
        name = clean(person.name)
        # Whatever the model returns must be on the page; a name it made up is dropped.
        if not looks_like_name(name) or normalize_text(name) not in haystack:
            continue
        title = clean(person.title) if person.title else None
        if title and normalize_text(title) not in haystack:
            title = None
        found.append(
            ContactCandidate(
                full_name=name, source=Source.TEAM_PAGE, confidence=0.7, source_url=url, title=title
            )
        )
    return found


async def from_team_pages(
    fetcher: PageFetcher,
    domain: str,
    *,
    careers_url: str | None,
    llm: LLM,
    model: str,
    max_pages: int,
) -> list[ContactCandidate]:
    home = f"https://{domain}/"
    urls: list[str] = []
    for start in (home, careers_url):
        try:
            host = httpx.URL(start).host if start else None
        except httpx.InvalidURL:
            # A careers URL stored from an earlier lookup can be malformed; the home page still
            # gets searched.
            continue
        if not start or not host or not on_site(host, domain):
            continue
        response = await fetcher.get(start)
        if response is not None:
            urls += people_page_links(response.text, str(response.url), domain)
    urls += [f"https://{domain}{path}" for path in PEOPLE_PATHS]

    found: list[ContactCandidate] = []
    fetched: set[str] = set()
    for url in dict.fromkeys(u.rstrip("/") for u in urls):
        if len(fetched) >= max_pages:
            break
        response = await fetcher.get(url)
        if response is None or str(response.url).rstrip("/") in fetched:
            continue
        fetched.add(str(response.url).rstrip("/"))
        people = parse_people_cards(response.text, str(response.url))
        if len(people) < 2:
            try:
                people = await extract_with_llm(llm, model, response.text, str(response.url))
            except LLMError as exc:
                log.info("contacts.page_llm_failed", url=url, error=str(exc))
        found += people
    log.info("contacts.team_pages", domain=domain, pages=len(fetched), people=len(found))
    return found
