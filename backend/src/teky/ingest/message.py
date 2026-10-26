import re
from dataclasses import dataclass
from datetime import UTC, datetime
from email import message_from_bytes, policy
from email.message import EmailMessage
from email.utils import parseaddr, parsedate_to_datetime

_TAGS = re.compile(r"<[^>]+>")
# Where a job read from an email with no link of its own points: the message, not a form.
GMAIL_HOST = "mail.google.com"


@dataclass(frozen=True, slots=True)
class MailMessage:
    gmail_id: str
    subject: str
    sender: str
    sender_name: str
    date: datetime | None
    html: str | None
    text: str | None

    @property
    def sender_domain(self) -> str:
        return self.sender.rpartition("@")[2].lower()

    @property
    def gmail_url(self) -> str:
        """The message in Gmail's web app, for a job with no link of its own."""
        return f"https://{GMAIL_HOST}/mail/u/0/#all/{self.gmail_id}"

    @property
    def plain_text(self) -> str:
        """The text part, or the HTML one with its tags taken out when there's no text part."""
        return self.text or _TAGS.sub(" ", self.html or "")


def parse_rfc822(
    raw: bytes, *, gmail_id: str = "", received_at: datetime | None = None
) -> MailMessage:
    msg = message_from_bytes(raw, policy=policy.default)
    assert isinstance(msg, EmailMessage)
    name, address = parseaddr(str(msg.get("From", "")))
    return MailMessage(
        gmail_id=gmail_id,
        subject=" ".join(str(msg.get("Subject", "")).split()),
        sender=address.lower(),
        sender_name=name,
        date=_header_date(msg) or received_at,
        html=_body(msg, "html"),
        text=_body(msg, "plain"),
    )


def _header_date(msg: EmailMessage) -> datetime | None:
    value = msg.get("Date")
    if not value:
        return None
    try:
        date = parsedate_to_datetime(str(value))
    except (TypeError, ValueError):
        return None
    return date if date.tzinfo else date.replace(tzinfo=UTC)


def _body(msg: EmailMessage, subtype: str) -> str | None:
    part = msg.get_body(preferencelist=(subtype,))
    if part is None:
        return None
    content = part.get_content()
    return content if isinstance(content, str) else None
