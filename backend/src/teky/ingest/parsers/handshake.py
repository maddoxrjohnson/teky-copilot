import re
from urllib.parse import urlsplit

from teky.domain.enums import JobSource
from teky.domain.jobs import JobPosting
from teky.ingest.message import MailMessage
from teky.ingest.parsers.common import (
    Card,
    Details,
    details,
    has_job_link,
    is_noise,
    on_domain,
    parse_cards,
    sent_from,
)

SOURCE = JobSource.HANDSHAKE

_JOB_PATH = re.compile(r"^/(?:stu/)?jobs/(\d+)/?$")
_ALERT = re.compile(
    r"\bjobs?\b|\bintern(?:ship)?s?\b|\bopportunit|\broles?\b|\bsaved search\b", re.I
)
_NOT_ALERT = re.compile(r"\bapplication\b|\bapplied\b|\bmessage\b|\bevent\b", re.IGNORECASE)


def detect(message: MailMessage) -> bool:
    if not sent_from(message, "joinhandshake.com"):
        return False
    subject = message.subject
    if _NOT_ALERT.search(subject):
        return False
    # Detection reads only From, subject and links: alerts reach Teky forwarded from a school
    # account, so To is that account's address rather than this mailbox's.
    return bool(_ALERT.search(subject)) or has_job_link(message.html, job_id)


def job_id(url: str) -> str | None:
    if not on_domain(url, "joinhandshake.com"):
        return None
    match = _JOB_PATH.match(urlsplit(url).path)
    return match.group(1) if match else None


def canonical_url(external_id: str) -> str:
    return f"https://app.joinhandshake.com/jobs/{external_id}"


def parse(message: MailMessage) -> list[JobPosting]:
    return parse_cards(
        message, source=SOURCE, job_id=job_id, canonical_url=canonical_url, read=_read
    )


def _read(card: Card) -> tuple[str | None, Details]:
    # Handshake puts the employer above the title, and often wraps the whole card in one link.
    if card.title is not None:
        employer = [line for line in card.before if not is_noise(line)][-1:]
        return card.title, details(employer + card.after)
    lines = [line for line in card.lines if not is_noise(line)]
    if len(lines) < 2:
        return None, Details()
    return lines[1], details([lines[0], *lines[2:]])
