from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from teky.config import Settings
from teky.db.models import OAuthCredential
from teky.domain.enums import NotificationKind
from teky.ingest.gmail import PROVIDER
from teky.services.notifications import notify

REMIND_BEFORE = timedelta(hours=24)


@dataclass(frozen=True, slots=True)
class GmailStatus:
    connected: bool
    connected_at: datetime | None = None
    # None when the token doesn't expire on a schedule (an app published to production).
    expires_at: datetime | None = None
    expired: bool = False

    def expires_soon(self, now: datetime) -> bool:
        if self.expires_at is None or self.expired:
            return False
        return self.expires_at - REMIND_BEFORE <= now < self.expires_at


async def gmail_status(
    session: AsyncSession, settings: Settings, now: datetime | None = None
) -> GmailStatus:
    now = now or datetime.now(UTC)
    row = (
        await session.execute(
            select(OAuthCredential.connected_at, OAuthCredential.expired_at).where(
                OAuthCredential.provider == PROVIDER
            )
        )
    ).first()
    if row is None:
        return GmailStatus(connected=False)
    connected_at, expired_at = row
    ttl = settings.gmail_token_ttl_days
    expires_at = connected_at + timedelta(days=ttl) if ttl else None
    expired = expired_at is not None or (expires_at is not None and now >= expires_at)
    return GmailStatus(
        connected=True, connected_at=connected_at, expires_at=expires_at, expired=expired
    )


async def queue_expiry_reminder(
    sessionmaker: async_sessionmaker[AsyncSession],
    *,
    settings: Settings,
    now: datetime | None = None,
    alert_emails: Callable[[], bool] = lambda: False,
) -> bool:
    """Queue the "expires tomorrow" email once per consent; False if not due or already queued."""
    now = now or datetime.now(UTC)
    async with sessionmaker() as session, session.begin():
        status = await gmail_status(session, settings, now)
        if status.connected_at is None or status.expires_at is None:
            return False
        if not status.expires_soon(now):
            return False
        return await notify(
            session,
            NotificationKind.GMAIL_EXPIRING,
            {"expires_at": status.expires_at.isoformat(), "alert_emails": alert_emails()},
            # Keyed by the consent, so reconnecting gets the new connection its own reminder.
            dedupe_key=f"gmail-expiring:{status.connected_at.isoformat()}",
        )
