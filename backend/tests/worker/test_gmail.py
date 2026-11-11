from datetime import UTC, datetime, timedelta

import pytest
from pydantic import SecretStr
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from teky.config import Settings
from teky.db.models import Notification, OAuthCredential
from teky.domain.enums import NotificationKind
from teky.ingest.gmail import PROVIDER
from teky.ingest.tokens import TokenCipher, save_token
from teky.worker import applications as application_jobs
from teky.worker import main
from teky.worker import notifications as notification_jobs


def test_the_expiry_reminder_is_checked_hourly() -> None:
    crons = {job.name: job for job in main.WorkerSettings.cron_jobs}
    assert crons["cron:remind_gmail_expiry"].minute == 30
    assert crons["cron:remind_gmail_expiry"].hour is None


@pytest.mark.db
async def test_the_worker_queues_the_reminder_but_not_in_a_demo(
    committed: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    keyed = settings.model_copy(update={"secret_key": SecretStr("a long enough test key")})
    async with committed() as session, session.begin():
        await save_token(session, TokenCipher(keyed), PROVIDER, '{"token": "t"}', ["a"])
        almost = datetime.now(UTC) - timedelta(days=keyed.gmail_token_ttl_days, hours=-2)
        await session.execute(update(OAuthCredential).values(connected_at=almost))

    demo = keyed.model_copy(update={"demo": True})
    assert not await notification_jobs.remind_gmail_expiry(
        {"settings": demo, "sessionmaker": committed}
    )
    assert await notification_jobs.remind_gmail_expiry(
        {"settings": keyed, "sessionmaker": committed}
    )

    async with committed() as session:
        kinds = list(await session.scalars(select(Notification.kind)))
    assert kinds == [NotificationKind.GMAIL_EXPIRING]


@pytest.mark.db
async def test_outside_applications_are_looked_for_hourly_unless_gmail_is_unavailable(
    committed: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    crons = {job.name: job for job in main.WorkerSettings.cron_jobs}
    assert crons["cron:import_outside_applications"].minute == 17
    assert crons["cron:import_outside_applications"].max_tries == 1

    keyed = settings.model_copy(update={"secret_key": SecretStr("a long enough test key")})
    demo = keyed.model_copy(update={"demo": True})
    for unavailable in (demo, keyed):
        ctx = {"settings": unavailable, "sessionmaker": committed, "llm": None}
        assert await application_jobs.import_outside_applications(ctx) == 0
