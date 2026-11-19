from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from email.message import EmailMessage
from typing import Protocol

import structlog
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from teky.apply.profile import ProfileError, load_profile
from teky.config import Settings
from teky.ingest.gmail import PROVIDER, GmailAuthError, GmailClient
from teky.ingest.service import open_gmail
from teky.ingest.tokens import TokenStoreError, stored_scopes

log = structlog.get_logger()


@dataclass(frozen=True, slots=True)
class Message:
    subject: str
    text: str
    html: str


class Notifier(Protocol):
    async def send(self, message: Message) -> None: ...


class LogNotifier:
    """Stands in while Gmail was never connected, so notifications still show up in the
    worker log."""

    async def send(self, message: Message) -> None:
        # The body can quote answers from the application; the subject only names the job.
        log.info("notification", subject=message.subject)


class GmailNotifier:
    def __init__(self, gmail: GmailClient, to: str) -> None:
        self.gmail = gmail
        self.to = to

    async def send(self, message: Message) -> None:
        email = EmailMessage()
        # Gmail fills in From with the connected account.
        email["To"] = self.to
        email["Subject"] = message.subject
        email.set_content(message.text)
        email.add_alternative(message.html, subtype="html")
        await self.gmail.send(email)


def recipient(settings: Settings) -> str | None:
    if settings.notify_email:
        return settings.notify_email
    try:
        return load_profile(settings.profile_path).email
    except ProfileError:
        return None


@asynccontextmanager
async def open_notifier(
    sessionmaker: async_sessionmaker[AsyncSession], settings: Settings
) -> AsyncIterator[Notifier | None]:
    """How to send notifications right now. None means not now: Gmail is connected but
    unusable, or there's no one to send to, and what's due stays pending until that's fixed."""
    if settings.demo:
        yield LogNotifier()
        return
    async with sessionmaker() as session:
        scopes = await stored_scopes(session, PROVIDER)
    if settings.secret_key is None or scopes is None or settings.gmail_readonly:
        yield LogNotifier()
        return
    to = recipient(settings)
    if to is None:
        log.warning("notify.no_recipient")
        yield None
        return
    async with AsyncExitStack() as stack:
        try:
            gmail = await stack.enter_async_context(open_gmail(sessionmaker, settings))
        except (GmailAuthError, TokenStoreError) as exc:
            log.warning("notify.gmail_unavailable", error=str(exc))
            yield None
        else:
            yield GmailNotifier(gmail, to)
