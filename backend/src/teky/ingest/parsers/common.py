import base64
import binascii
import json
import re
import zlib
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qsl, urlsplit

from selectolax.lexbor import LexborHTMLParser, LexborNode

from teky.domain.enums import JobSource, Workplace
from teky.domain.jobs import JobPosting
from teky.ingest.message import MailMessage

type JobIdFinder = Callable[[str], str | None]

_BLOCK_TAGS = frozenset(
    {
        "address", "article", "blockquote", "br", "center", "dd", "div", "dl", "dt", "footer",
        "h1", "h2", "h3", "h4", "h5", "h6", "header", "hr", "li", "ol", "p", "section", "table",
        "tbody", "td", "th", "thead", "tr", "ul",
    }
)  # fmt: skip
_SKIPPED_TAGS = frozenset({"head", "script", "style", "title", "noscript"})
# Preheader padding in marketing mail is built from these invisible characters.
_INVISIBLE = re.compile("[\u00ad\u034f\u200b-\u200f\u2060\ufeff]")
_SEPARATOR_ONLY = re.compile("^[\\s\u00b7\u2022|\\-\u2013\u2014,]*$")
_PARTS = re.compile("\\s+[\u00b7\u2022|]\\s+|\\s+[\u2013\u2014]\\s+")

_BADGE = re.compile(
    r"""^(?:
        easy\ apply | easily\ apply | actively\ recruiting | actively\ hiring | promoted
        | sponsored | new | new\ to\ you | urgently\ hiring | hiring\ multiple\ candidates
        | responsive\ employer | top\ applicant | be\ an\ early\ applicant | early\ applicant
        | apply\ with\ resume\ &\ profile | featured | top\ match | great\ match | good\ match
    )$""",
    re.IGNORECASE | re.VERBOSE,
)
_CHROME = re.compile(
    r"""^(?:
        view(?:\ (?:job|details|company|all.*))? | see\ (?:all|more|company).*
        | apply(?:\ now)? | save(?:\ job)?
        | just\ posted | today | yesterday | .*\bago | posted\b.* | reposted\b.*
        | \d+\+?\ applicants?
        | .*\bconnections?\b.* | .*\balumni\b.* | .*\bwork\ here\b.* | viewed | \d(?:\.\d)?\s*★?
        | ★+ | \d+(?:\.\d)?\ (?:out\ of\ 5|stars?) | more\ jobs.* | job\ alert.*
    )$""",
    re.IGNORECASE | re.VERBOSE,
)
_SALARY = re.compile(
    r"[$€£]\s?\d|\b\d+(?:\.\d+)?\s?[kK]\b|\b(?:per|an|a)\s(?:hour|year|month)\b|/\s?(?:hr|yr|hour|year)\b",
)
_EMPLOYMENT = re.compile(
    r"^(?:full[\s-]?time|part[\s-]?time|internship|intern|contract|temporary|co-op|seasonal"
    r"|on-campus|fellowship|job)(?:\s(?:job|role|position))?$",
    re.IGNORECASE,
)
_WORKPLACE_ONLY = re.compile(r"^\(?(?:remote|hybrid|on[\s-]?site|in[\s-]office)\)?$", re.IGNORECASE)
_WORKPLACE_SUFFIX = re.compile(
    r"\s*[(\[]\s*(?:remote|hybrid|on[\s-]?site|in[\s-]office)\s*[)\]]\s*$", re.IGNORECASE
)
_WORKPLACE_PREFIX = re.compile(
    r"^(?:hybrid|remote|on[\s-]?site)(?:\s(?:work|remote))?\s+in\s+", re.IGNORECASE
)
_LOCATION = re.compile(
    r",\s*[A-Z]{2}\b|,\s*[A-Z][a-z]+|\b(?:remote|anywhere|united states|usa|worldwide)\b",
    re.IGNORECASE,
)
_NESTED_URL_KEYS = frozenset({"url", "u", "dest", "destination", "redirect", "target", "r", "q"})
# base64 of a gzip header; Indeed's cts.indeed.com/v3/<blob> links carry gzipped JSON.
_GZIP_B64 = "H4sI"
_MAX_UNZIPPED = 64 * 1024


@dataclass(frozen=True, slots=True)
class Card:
    external_id: str
    href: str
    lines: list[str]
    title_index: int | None

    @property
    def title(self) -> str | None:
        return None if self.title_index is None else self.lines[self.title_index]

    @property
    def before(self) -> list[str]:
        return self.lines[: self.title_index or 0]

    @property
    def after(self) -> list[str]:
        start = 0 if self.title_index is None else self.title_index + 1
        return self.lines[start:]


@dataclass(slots=True)
class Details:
    company: str | None = None
    location: str | None = None
    salary: str | None = None
    badges: list[str] = field(default_factory=list)
    employment_type: str | None = None
    rest: list[str] = field(default_factory=list)


def clean(text: str) -> str:
    return " ".join(_INVISIBLE.sub("", text).split())


def text_lines(node: LexborNode) -> list[str]:
    lines: list[str] = []
    current: list[str] = []

    def flush() -> None:
        line = clean(" ".join(current))
        current.clear()
        if line and not _SEPARATOR_ONLY.match(line):
            lines.append(line)

    def walk(parent: LexborNode) -> None:
        for child in parent.iter(include_text=True):
            tag = child.tag or ""
            if tag == "-text":
                current.append(child.text_content or "")
            elif tag in _SKIPPED_TAGS:
                continue
            elif tag in _BLOCK_TAGS:
                flush()
                walk(child)
                flush()
            else:
                walk(child)

    walk(node)
    flush()
    return lines


def candidate_urls(href: str, depth: int = 0) -> Iterator[str]:
    """Yield the link itself, then any URLs wrapped inside it by click trackers.

    Trackers are never followed: what can't be decoded from the link text is left alone.
    """
    href = href.strip()
    if not href.lower().startswith(("http://", "https://")):
        return
    yield href
    if depth >= 2:
        return
    parts = urlsplit(href)
    for key, value in parse_qsl(parts.query, keep_blank_values=False):
        nested = value if value.lower().startswith("http") else _base64_url(value)
        if nested and (key.lower() in _NESTED_URL_KEYS or nested != value):
            yield from candidate_urls(nested, depth + 1)
    for segment in parts.path.split("/"):
        if segment.startswith(_GZIP_B64):
            for nested in _gzipped_urls(segment):
                yield from candidate_urls(nested, depth + 1)


def _base64_url(value: str) -> str | None:
    if len(value) < 16:
        return None
    try:
        decoded = base64.urlsafe_b64decode(value + "=" * (-len(value) % 4)).decode()
    except (binascii.Error, UnicodeDecodeError, ValueError):
        return None
    return decoded if decoded.startswith(("http://", "https://")) else None


def _gzipped_urls(segment: str) -> list[str]:
    try:
        packed = base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4))
        unzip = zlib.decompressobj(wbits=31)
        payload = json.loads(unzip.decompress(packed, _MAX_UNZIPPED))
    except (binascii.Error, zlib.error, ValueError):
        return []
    found: list[str] = []
    stack = [payload]
    while stack:
        item = stack.pop()
        if isinstance(item, dict):
            stack.extend(item.values())
        elif isinstance(item, list):
            stack.extend(item)
        elif isinstance(item, str) and item.startswith(("http://", "https://")):
            found.append(item)
    return found


def host_of(url: str) -> str:
    return (urlsplit(url).hostname or "").lower()


def on_domain(url: str, domain: str) -> bool:
    return _within(host_of(url), domain)


def sent_from(message: MailMessage, *domains: str) -> bool:
    return any(_within(message.sender_domain, domain) for domain in domains)


def _within(host: str, domain: str) -> bool:
    return host == domain or host.endswith("." + domain)


def has_job_link(html: str | None, job_id: JobIdFinder) -> bool:
    return any(
        job_id(url)
        for anchor in LexborHTMLParser(html or "").css("a[href]")
        for url in candidate_urls(anchor.attributes.get("href") or "")
    )


def find_cards(html: str, job_id: JobIdFinder) -> list[Card]:
    """Group an alert's links by the job they point at, then read each job's card.

    Alert templates change often, so this anchors on job-link URLs rather than CSS classes:
    a card is the largest element around a job's links that holds no other job's links.
    """
    tree = LexborHTMLParser(html)
    anchors: dict[str, list[LexborNode]] = {}
    hrefs: dict[str, str] = {}
    owner: dict[int, str] = {}
    for anchor in tree.css("a[href]"):
        for url in candidate_urls(anchor.attributes.get("href") or ""):
            found = job_id(url)
            if found:
                anchors.setdefault(found, []).append(anchor)
                hrefs.setdefault(found, url)
                owner[anchor.mem_id] = found
                break

    cards = []
    lone = len(anchors) == 1
    for external_id, links in anchors.items():
        container = _card_container(links[0], external_id, owner, lone=lone)
        lines = text_lines(container)
        title = _link_title(links)
        title_index = lines.index(title) if title in lines else None
        cards.append(Card(external_id, hrefs[external_id], lines, title_index))
    return cards


def _card_container(
    start: LexborNode, external_id: str, owner: dict[int, str], *, lone: bool
) -> LexborNode:
    node = start
    while (parent := node.parent) is not None and parent.tag not in ("body", "html"):
        owners = {owner.get(a.mem_id) for a in parent.css("a[href]")}
        if owners - {external_id, None}:
            break
        # Without a neighbouring job to stop at, a lone card would grow into the whole email;
        # unrelated links (headers, footers) mark where it ends once it has some text. With
        # neighbours they don't: a card can link to its own company page.
        if lone and None in owners and len(text_lines(node)) >= 2:
            break
        node = parent
    return node


def _link_title(links: list[LexborNode]) -> str | None:
    for link in links:
        lines = [line for line in text_lines(link) if not is_noise(line)]
        if len(lines) == 1:
            return lines[0]
    return None


def is_noise(line: str) -> bool:
    return bool(_BADGE.match(line) or _CHROME.match(line))


def details(lines: list[str]) -> Details:
    """Sort a card's non-title lines, assuming the company comes before the location."""
    found = Details()
    for line in lines:
        parts = [part.strip() for part in _PARTS.split(line) if part.strip()]
        for index, part in enumerate(parts):
            if _BADGE.match(part):
                found.badges.append(part)
            elif _CHROME.match(part):
                continue
            elif _SALARY.search(part):
                found.salary = found.salary or part
            elif _EMPLOYMENT.match(part):
                found.employment_type = found.employment_type or part
            elif _WORKPLACE_ONLY.match(part):
                found.rest.append(part)
                if found.location is None and found.company is not None:
                    found.location = part.strip("()")
            elif found.company is None and (index == 0 or not looks_like_location(part)):
                found.company = part
            elif found.location is None and (looks_like_location(part) or len(part) <= 60):
                found.location = part
            else:
                found.rest.append(part)
    return found


def looks_like_location(text: str) -> bool:
    return bool(_LOCATION.search(text)) and len(text) <= 80


def guess_workplace(*texts: str | None) -> Workplace:
    joined = " ".join(t for t in texts if t).lower()
    if "hybrid" in joined:
        return Workplace.HYBRID
    if re.search(r"\bremote\b", joined):
        return Workplace.REMOTE
    if re.search(r"\bon[\s-]?site\b|\bin[\s-]office\b|\bin[\s-]person\b", joined):
        return Workplace.ONSITE
    return Workplace.UNKNOWN


def clean_location(location: str | None) -> str | None:
    if not location:
        return None
    if _WORKPLACE_ONLY.match(location):
        return location.strip("()").title() if "remote" in location.lower() else None
    location = _WORKPLACE_PREFIX.sub("", _WORKPLACE_SUFFIX.sub("", location))
    return location.strip() or None


def build_posting(
    message: MailMessage,
    *,
    source: JobSource,
    external_id: str,
    url: str,
    title: str,
    found: Details,
    confidence: str = "high",
    workplace: Workplace = Workplace.UNKNOWN,
) -> JobPosting | None:
    if not found.company or not title:
        return None
    raw: dict[str, Any] = {
        "gmail_id": message.gmail_id,
        "subject": message.subject,
        "confidence": confidence,
    }
    if found.salary:
        raw["salary"] = found.salary
    if found.badges:
        raw["badges"] = found.badges
    if found.employment_type:
        raw["employment_type"] = found.employment_type
    return JobPosting(
        company_name=found.company,
        title=title,
        apply_url=url,
        source=source,
        external_id=external_id,
        url=url,
        location=clean_location(found.location),
        workplace=(
            guess_workplace(found.location, title, *found.rest)
            if workplace is Workplace.UNKNOWN
            else workplace
        ),
        posted_at=None,
        raw=raw,
    )


def read_title_first(card: Card) -> tuple[str | None, Details]:
    return card.title, details(card.after)


def parse_cards(
    message: MailMessage,
    *,
    source: JobSource,
    job_id: JobIdFinder,
    canonical_url: Callable[[str], str],
    read: Callable[[Card], tuple[str | None, Details]] = read_title_first,
) -> list[JobPosting]:
    postings = []
    for card in find_cards(message.html or "", job_id):
        title, found = read(card)
        if title is None:
            continue
        posting = build_posting(
            message,
            source=source,
            external_id=card.external_id,
            url=canonical_url(card.external_id),
            title=title,
            found=found,
        )
        if posting is not None:
            postings.append(posting)
    return postings
