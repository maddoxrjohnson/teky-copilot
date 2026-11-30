from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from pydantic import SecretStr
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from teky.config import Settings
from teky.db.models import Notification, OAuthCredential
from teky.domain.enums import NotificationKind
from teky.ingest.gmail import PROVIDER
from teky.ingest.tokens import TokenCipher, mark_expired, save_token
from teky.services.gmail_access import GmailStatus, gmail_status, queue_expiry_reminder
from teky.services.notifications import render_gmail_expiring, schedule_digest

pytestmark = pytest.mark.db

CONNECTED = datetime(2026, 10, 13, 9, 0, tzinfo=UTC)
EXPIRES = CONNECTED + timedelta(days=7)


@pytest.fixture
def sessions(db: AsyncSession) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(
        bind=db.bind, expire_on_commit=False, join_transaction_mode="create_savepoint"
    )


@pytest.fixture
def keyed(settings: Settings) -> Settings:
    return settings.model_copy(
        update={"secret_key": SecretStr("a long enough test key"), "gmail_token_ttl_days": 7}
    )


async def connect(db: AsyncSession, settings: Settings, at: datetime = CONNECTED) -> None:
    await save_token(db, TokenCipher(settings), PROVIDER, '{"token": "t"}', ["a"])
    await db.execute(update(OAuthCredential).values(connected_at=at))


async def reminders(db: AsyncSession) -> list[Notification]:
    rows = await db.scalars(
        select(Notification).where(Notification.kind == NotificationKind.GMAIL_EXPIRING)
    )
    return list(rows)


async def test_status_without_a_connection(db: AsyncSession, keyed: Settings) -> None:
    assert await gmail_status(db, keyed) == GmailStatus(connected=False)


async def test_status_counts_the_ttl_from_the_consent(db: AsyncSession, keyed: Settings) -> None:
    await connect(db, keyed)
    status = await gmail_status(db, keyed, CONNECTED + timedelta(days=1))
    assert status == GmailStatus(
        connected=True, connected_at=CONNECTED, expires_at=EXPIRES, expired=False
    )
    assert (await gmail_status(db, keyed, EXPIRES)).expired


async def test_a_ttl_of_zero_never_expires(
    db: AsyncSession, sessions: async_sessionmaker[AsyncSession], keyed: Settings
) -> None:
    published = keyed.model_copy(update={"gmail_token_ttl_days": 0})
    await connect(db, published)
    status = await gmail_status(db, published, CONNECTED + timedelta(days=60))
    assert (status.expires_at, status.expired) == (None, False)
    soon = EXPIRES - timedelta(hours=1)
    assert not await queue_expiry_reminder(sessions, settings=published, now=soon)


async def test_a_refused_token_reads_as_expired(db: AsyncSession, keyed: Settings) -> None:
    await connect(db, keyed)
    assert await mark_expired(db, PROVIDER)
    assert not await mark_expired(db, PROVIDER)
    assert (await gmail_status(db, keyed, CONNECTED + timedelta(hours=1))).expired


async def test_the_reminder_waits_for_the_last_day(
    db: AsyncSession, sessions: async_sessionmaker[AsyncSession], keyed: Settings
) -> None:
    await connect(db, keyed)
    early = EXPIRES - timedelta(hours=25)
    assert not await queue_expiry_reminder(sessions, settings=keyed, now=early)
    assert await reminders(db) == []

    last_day = EXPIRES - timedelta(hours=23)
    assert await queue_expiry_reminder(
        sessions, settings=keyed, now=last_day, alert_emails=lambda: True
    )
    [note] = await reminders(db)
    assert note.payload == {"expires_at": EXPIRES.isoformat(), "alert_emails": True}
    assert note.available_at <= datetime.now(UTC)


async def test_digest_only_warns_in_the_last_digest_before_gmail_lapses(
    db: AsyncSession, sessions: async_sessionmaker[AsyncSession], keyed: Settings
) -> None:
    zone = ZoneInfo("America/New_York")
    # Lapses just after the 08:00 digest, so the digest a day earlier is the last one in time.
    lapses = datetime(2026, 10, 21, 8, 15, tzinfo=zone)
    await connect(db, keyed, at=lapses - timedelta(days=7))
    digest_hour = datetime(2026, 10, 20, 8, 0, tzinfo=zone)

    assert not await queue_expiry_reminder(sessions, settings=keyed, now=digest_hour)

    quiet = keyed.model_copy(update={"notify_digest_only": True, "digest_hour": 8})
    assert await queue_expiry_reminder(sessions, settings=quiet, now=digest_hour)
    assert await schedule_digest(
        sessions, settings=quiet, zone=zone, now=digest_hour + timedelta(minutes=5)
    )
    digest = await db.scalar(
        select(Notification).where(Notification.kind == NotificationKind.DIGEST)
    )
    assert digest is not None
    assert [alert["kind"] for alert in digest.payload["alerts"]] == ["gmail_expiring"]


async def test_the_reminder_goes_once_per_connection(
    db: AsyncSession, sessions: async_sessionmaker[AsyncSession], keyed: Settings
) -> None:
    await connect(db, keyed)
    soon = EXPIRES - timedelta(hours=10)
    assert await queue_expiry_reminder(sessions, settings=keyed, now=soon)
    assert not await queue_expiry_reminder(sessions, settings=keyed, now=soon + timedelta(hours=1))
    assert len(await reminders(db)) == 1

    # A fresh consent is a new connection, with a reminder of its own a week later.
    reconnected = EXPIRES - timedelta(hours=2)
    await connect(db, keyed, at=reconnected)
    assert not await queue_expiry_reminder(sessions, settings=keyed, now=soon + timedelta(hours=2))
    later = reconnected + timedelta(days=7) - timedelta(hours=3)
    assert await queue_expiry_reminder(sessions, settings=keyed, now=later)
    assert len(await reminders(db)) == 2


async def test_no_reminder_once_it_has_lapsed(
    db: AsyncSession, sessions: async_sessionmaker[AsyncSession], keyed: Settings
) -> None:
    await connect(db, keyed)
    assert not await queue_expiry_reminder(sessions, settings=keyed, now=EXPIRES)
    await mark_expired(db, PROVIDER)
    soon = EXPIRES - timedelta(hours=5)
    assert not await queue_expiry_reminder(sessions, settings=keyed, now=soon)
    assert await reminders(db) == []


async def test_reconnecting_clears_the_expiry(db: AsyncSession, keyed: Settings) -> None:
    await connect(db, keyed)
    await mark_expired(db, PROVIDER)
    await save_token(db, TokenCipher(keyed), PROVIDER, '{"token": "new"}', ["a"])
    status = await gmail_status(db, keyed)
    assert not status.expired
    assert status.connected_at is not None
    assert status.connected_at > CONNECTED


def test_the_reminder_links_to_reconnecting(settings: Settings) -> None:
    hosted = settings.model_copy(update={"public_url": "https://teky.example.com/"})
    message = render_gmail_expiring({"expires_at": EXPIRES.isoformat()}, hosted)
    assert message.subject == "Teky: Gmail access expires tomorrow"
    assert "Tue Oct 20, 09:00 UTC" in message.text
    assert "Reconnect Gmail: https://teky.example.com/api/gmail/connect" in message.text
    assert f"{settings.web_origin}/settings" in message.text
    assert 'href="https://teky.example.com/api/gmail/connect"' in message.html
    assert "teky auth gmail" not in message.text + message.html
    assert "job alerts" not in message.text


def test_the_reminder_mentions_job_alerts_only_when_they_are_read(settings: Settings) -> None:
    payload = {"expires_at": EXPIRES.isoformat(), "alert_emails": True}
    message = render_gmail_expiring(payload, settings)
    assert "job alerts, confirmations or security codes" in message.text
    assert "job alerts" in message.html
