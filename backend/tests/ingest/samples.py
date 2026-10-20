from pathlib import Path

from teky.ingest.message import MailMessage, parse_rfc822

# Hand-maintained imitations of real alerts, not captured mail: they only show the parsers agree
# with what the templates were assumed to look like. Add a scrubbed real alert when one arrives.
EMAILS = Path(__file__).parents[1] / "fixtures/emails"


def load_email(name: str, gmail_id: str | None = None) -> MailMessage:
    raw = (EMAILS / f"{name}.synthetic.eml").read_bytes()
    return parse_rfc822(raw, gmail_id=gmail_id or name)


def mail(sender: str, subject: str, html: str = "") -> MailMessage:
    return MailMessage(
        gmail_id="m1",
        subject=subject,
        sender=sender,
        sender_name="",
        date=None,
        html=html,
        text=None,
    )


class FakeMailbox:
    def __init__(self, *messages: MailMessage) -> None:
        self.messages = {m.gmail_id: m for m in messages}
        self.queries: list[str] = []
        self.fetched: list[str] = []

    async def list_message_ids(self, query: str) -> list[str]:
        self.queries.append(query)
        return list(self.messages)

    async def get_message(self, message_id: str) -> MailMessage:
        self.fetched.append(message_id)
        return self.messages[message_id]
