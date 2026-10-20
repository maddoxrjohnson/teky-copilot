import re
from urllib.parse import parse_qs, urlsplit

from teky.domain.enums import JobSource
from teky.domain.jobs import JobPosting
from teky.ingest.message import MailMessage
from teky.ingest.parsers.common import on_domain, parse_cards, sent_from

SOURCE = JobSource.INDEED

_JOB_KEY = re.compile(r"^[0-9a-f]{16}$")
_NOT_ALERT = re.compile(r"\bapplication\b|\bapplied\b|\binterview\b|\bmessage\b", re.IGNORECASE)


def detect(message: MailMessage) -> bool:
    if not sent_from(message, "indeed.com"):
        return False
    subject = message.subject.lower()
    return "job" in subject and not _NOT_ALERT.search(subject)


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
    return parse_cards(message, source=SOURCE, job_id=job_id, canonical_url=canonical_url)
