import re
from urllib.parse import urlsplit

from teky.domain.enums import JobSource
from teky.domain.jobs import JobPosting
from teky.ingest.message import MailMessage
from teky.ingest.parsers.common import has_job_link, on_domain, parse_cards, sent_from

SOURCE = JobSource.HIRINGCAFE

_JOB_PATH = re.compile(r"^/(?:viewjob|job|jobs)/([A-Za-z0-9_-]{6,})/?$")


def detect(message: MailMessage) -> bool:
    if not sent_from(message, "hiring.cafe", "hiringcafe.com"):
        return False
    subject = message.subject.lower()
    if any(word in subject for word in ("job", "alert", "role", "opening")):
        return True
    return has_job_link(message.html, job_id)


def job_id(url: str) -> str | None:
    if not on_domain(url, "hiring.cafe"):
        return None
    match = _JOB_PATH.match(urlsplit(url).path)
    return match.group(1) if match else None


def canonical_url(external_id: str) -> str:
    return f"https://hiring.cafe/viewjob/{external_id}"


def parse(message: MailMessage) -> list[JobPosting]:
    return parse_cards(message, source=SOURCE, job_id=job_id, canonical_url=canonical_url)
