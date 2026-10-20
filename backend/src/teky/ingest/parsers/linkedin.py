import re
from urllib.parse import urlsplit

from teky.domain.enums import JobSource
from teky.domain.jobs import JobPosting
from teky.ingest.message import MailMessage
from teky.ingest.parsers.common import on_domain, parse_cards, sent_from

SOURCE = JobSource.LINKEDIN

# Alert links go through /comm/ and sometimes carry a title slug before the id.
_JOB_PATH = re.compile(r"^/(?:comm/)?jobs/view/(?:[^/]*-)?(\d{6,})/?$")
_NOT_ALERT = re.compile(r"\bapplication\b|\bapplied\b|\bviewed your\b|\bmessage\b", re.IGNORECASE)


def detect(message: MailMessage) -> bool:
    if not sent_from(message, "linkedin.com"):
        return False
    subject = message.subject.lower()
    return ("job" in subject or "jobalerts" in message.sender) and not _NOT_ALERT.search(subject)


def job_id(url: str) -> str | None:
    if not on_domain(url, "linkedin.com"):
        return None
    match = _JOB_PATH.match(urlsplit(url).path)
    return match.group(1) if match else None


def canonical_url(external_id: str) -> str:
    return f"https://www.linkedin.com/jobs/view/{external_id}/"


def parse(message: MailMessage) -> list[JobPosting]:
    return parse_cards(message, source=SOURCE, job_id=job_id, canonical_url=canonical_url)
