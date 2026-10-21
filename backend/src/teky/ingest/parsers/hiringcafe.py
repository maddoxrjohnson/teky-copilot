import hashlib
import re
from urllib.parse import urlsplit

from teky.domain.enums import JobSource
from teky.domain.jobs import JobPosting
from teky.ingest.message import MailMessage
from teky.ingest.parsers.common import (
    Details,
    build_posting,
    clean,
    has_job_link,
    on_domain,
    parse_cards,
    sent_from,
)

SOURCE = JobSource.HIRINGCAFE

_JOB_PATH = re.compile(r"^/(?:viewjob|job|jobs)/([A-Za-z0-9_-]{6,})/?$")
# The digest's plain-text part, one job per numbered entry:
#   1. Full-Stack Engineer Training Program - June 2027 Cohort
#      → https://u123.ct.sendgrid.net/ls/click?upn=...
#      Company: CVS Health
#      Location: Richmond (Remote)
#      Compensation: $64,890 - $173,040 / year
#      1+ years IT experience, ...
_ENTRY = re.compile(
    r"^[ \t]*\d+\.[ \t]+(?P<title>[^\n]+)\n"
    r"[ \t]*(?:→|->)[ \t]*\S+[ \t]*\n"
    r"[ \t]*Company:[ \t]*(?P<company>[^\n]+)\n"
    r"(?:[ \t]*Location:[ \t]*(?P<location>[^\n]+)\n)?"
    r"(?:[ \t]*Compensation:[ \t]*(?P<pay>[^\n]+)\n)?"
    r"(?:[ \t]*(?P<summary>[^\n]*\S[^\n]*))?",
    re.MULTILINE,
)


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
    # Older digests link each job on hiring.cafe; newer ones only through click tracking.
    return parse_cards(
        message, source=SOURCE, job_id=job_id, canonical_url=canonical_url
    ) or parse_text(message)


def parse_text(message: MailMessage) -> list[JobPosting]:
    """The plain-text digest. Its links are click-tracking redirects, which Teky never follows,
    so a job is keyed on what it says and points back at the email."""
    postings: dict[str, JobPosting] = {}
    for entry in _ENTRY.finditer((message.text or "").replace("\r\n", "\n")):
        title, company = clean(entry["title"]), clean(entry["company"])
        location = clean(entry["location"] or "") or None
        ident = "|".join((company, title, location or "")).casefold()
        external_id = "digest-" + hashlib.sha256(ident.encode()).hexdigest()[:24]
        found = Details(
            company=company,
            location=location,
            salary=clean(entry["pay"] or "") or None,
            rest=[clean(entry["summary"] or "")],
        )
        posting = build_posting(
            message,
            source=SOURCE,
            external_id=external_id,
            url=f"https://mail.google.com/mail/u/0/#all/{message.gmail_id}",
            title=title,
            found=found,
        )
        # A digest repeats a job under each saved search it matched.
        if posting is not None:
            postings.setdefault(external_id, posting)
    return list(postings.values())
