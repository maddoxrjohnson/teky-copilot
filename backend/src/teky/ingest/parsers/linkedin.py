import re
from urllib.parse import urlsplit

from teky.domain.enums import JobSource
from teky.domain.jobs import JobPosting
from teky.ingest.message import MailMessage
from teky.ingest.parsers.common import (
    Card,
    Details,
    build_posting,
    details,
    find_cards,
    has_job_link,
    is_noise,
    on_domain,
    parse_cards,
    sent_from,
)

SOURCE = JobSource.LINKEDIN

# Alert links go through /comm/ and sometimes carry a title slug before the id.
_JOB_PATH = re.compile(r"^/(?:comm/)?jobs/view/(?:[^/]*-)?(\d{6,})/?$")
_NOT_ALERT = re.compile(
    r"\bapplication\b|\bapplied\b|\bviewed your\b|\bmessage\b|\bwas sent to\b", re.IGNORECASE
)
# jobalerts-noreply only sends alerts. The others mix job picks (saved-job reminders,
# recommendations) with "open to work" nudges and upsells, so they count only with job links.
_ALERT_SENDERS = ("jobalerts-noreply@", "jobalerts@")
_JOB_SENDERS = ("jobs-noreply@", "messages-noreply@")
# The Premium "message the hiring manager" pitch names its one job only in the subject.
_HIRING = re.compile(r"^(?P<company>.+?) is hiring for (?P<title>.+)$")


def detect(message: MailMessage) -> bool:
    if not sent_from(message, "linkedin.com") or _NOT_ALERT.search(message.subject):
        return False
    if message.sender.startswith(_ALERT_SENDERS):
        return True
    return message.sender.startswith(_JOB_SENDERS) and has_job_link(message.html, job_id)


def job_id(url: str) -> str | None:
    if not on_domain(url, "linkedin.com"):
        return None
    match = _JOB_PATH.match(urlsplit(url).path)
    return match.group(1) if match else None


def canonical_url(external_id: str) -> str:
    return f"https://www.linkedin.com/jobs/view/{external_id}/"


def parse(message: MailMessage) -> list[JobPosting]:
    cards = find_cards(message.html or "", job_id)
    hiring = _HIRING.match(message.subject)
    if hiring and len(cards) == 1 and " is hiring for the " in " ".join(cards[0].lines):
        posting = build_posting(
            message,
            source=SOURCE,
            external_id=cards[0].external_id,
            url=canonical_url(cards[0].external_id),
            title=hiring["title"].strip(),
            found=Details(company=hiring["company"].strip()),
        )
        return [posting] if posting else []
    return parse_cards(
        message, source=SOURCE, job_id=job_id, canonical_url=canonical_url, read=_read
    )


def _read(card: Card) -> tuple[str | None, Details]:
    if card.title is not None:
        return card.title, details(card.after)
    # Recommendation mails wrap the whole card (title, company · location) in one link.
    start = next((i for i, line in enumerate(card.lines) if not is_noise(line)), None)
    if start is None or start + 1 >= len(card.lines):
        return None, Details()
    return card.lines[start], details(card.lines[start + 1 :])
