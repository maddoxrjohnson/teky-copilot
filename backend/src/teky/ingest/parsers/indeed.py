import hashlib
import re
from urllib.parse import parse_qs, urlsplit

from selectolax.lexbor import LexborHTMLParser

from teky.domain.enums import JobSource
from teky.domain.jobs import JobPosting
from teky.ingest.message import MailMessage
from teky.ingest.parsers.common import (
    Details,
    build_posting,
    candidate_urls,
    is_noise,
    looks_like_location,
    on_domain,
    parse_cards,
    sent_from,
    text_lines,
)

SOURCE = JobSource.INDEED

_JOB_KEY = re.compile(r"^[0-9a-f]{16}$")
_NOT_ALERT = re.compile(r"\bapplication\b|\bapplied\b|\binterview\b|\bmessage\b", re.IGNORECASE)
# Job match emails ("Junior Data Engineer @ World Pediatrics") pitch one job each.
_MATCH = re.compile(r"^(?P<title>.+?)\s+@\s+(?P<company>[^@]+)$")
_LABELS = frozenset(
    {
        "salary", "pay", "job type", "job types", "work setting", "work settings", "schedule",
        "schedules", "benefits", "shift", "shifts", "medical speciality",
        "job criteria missing from your profile",
    }
)  # fmt: skip
_END = frozenset(
    {"job description preview", "learn more", "do you want to get more jobs like this?"}
)


def detect(message: MailMessage) -> bool:
    if not sent_from(message, "indeed.com"):
        return False
    if _match_subject(message) is not None:
        # The subject is the job's title, which can say "Application Developer".
        return True
    subject = message.subject
    return "job" in subject.lower() and not _NOT_ALERT.search(subject)


def job_id(url: str) -> str | None:
    if not on_domain(url, "indeed.com"):
        return None
    params = parse_qs(urlsplit(url).query)
    # Sponsored entries link through /pagead/ with only an ad token; those have no stable id.
    for key in ("jk", "vjk"):
        for value in params.get(key, []):
            if _JOB_KEY.match(value.lower()):
                return value.lower()
    return None


def canonical_url(external_id: str) -> str:
    return f"https://www.indeed.com/viewjob?jk={external_id}"


def parse(message: MailMessage) -> list[JobPosting]:
    if (subject := _match_subject(message)) is not None:
        posting = _parse_match(message, *subject)
        return [posting] if posting else []
    return parse_cards(message, source=SOURCE, job_id=job_id, canonical_url=canonical_url)


def _match_subject(message: MailMessage) -> tuple[str, str] | None:
    if not sent_from(message, "match.indeed.com"):
        return None
    match = _MATCH.match(message.subject)
    return (match["title"].strip(), match["company"].strip()) if match else None


def _parse_match(message: MailMessage, title: str, company: str) -> JobPosting | None:
    tree = LexborHTMLParser(message.html or "")
    lines = text_lines(tree.body) if tree.body is not None else []
    key = next(
        (
            jk
            for anchor in tree.css("a[href]")
            for url in candidate_urls(anchor.attributes.get("href") or "")
            if (jk := job_id(url))
        ),
        None,
    )

    found = Details(company=company)
    start = next((i + 2 for i in range(len(lines)) if lines[i : i + 2] == [title, company]), None)
    if start is not None:
        sections = _sections(lines[start:])
        head = sections.get("", [])
        found.location = next((line for line in head if looks_like_location(line)), None)
        found.badges = [line for line in head if is_noise(line)]
        found.salary = next(iter(sections.get("salary") or sections.get("pay") or []), None)
        kinds = sections.get("job type") or sections.get("job types") or []
        found.employment_type = ", ".join(kinds) or None
        settings = sections.get("work setting") or sections.get("work settings") or []
        found.rest = ["On-site" if s.casefold() == "office" else s for s in settings]

    if key is not None:
        external_id, url = key, canonical_url(key)
    else:
        # A sponsored match links only through an ad click, so there's no job key to keep.
        ident = "|".join((company, title, found.location or "")).casefold()
        external_id = "match-" + hashlib.sha256(ident.encode()).hexdigest()[:24]
        url = f"https://mail.google.com/mail/u/0/#all/{message.gmail_id}"
    return build_posting(
        message, source=SOURCE, external_id=external_id, url=url, title=title, found=found
    )


def _sections(lines: list[str]) -> dict[str, list[str]]:
    sections: dict[str, list[str]] = {"": []}
    current = ""
    for line in lines:
        label = line.casefold()
        if label in _END:
            break
        if label in _LABELS:
            current = label
            sections.setdefault(current, [])
        else:
            sections[current].append(line)
    return sections
