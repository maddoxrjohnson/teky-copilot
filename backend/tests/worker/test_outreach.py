from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from teky.config import REPO_ROOT, Settings
from teky.db.models import Notification
from teky.domain.enums import NotificationKind
from teky.domain.outreach import OutreachStatus
from teky.worker import main
from teky.worker import outreach as outreach_jobs
from tests.factories import make_draft


def test_outreach_runs_on_its_own_beat_and_never_retries() -> None:
    crons = {job.name: job for job in main.WorkerSettings.cron_jobs}
    send, track = crons["cron:send_outreach"], crons["cron:track_outreach"]
    assert send.minute == set(range(2, 60, 5))
    assert track.minute == {7, 22, 37, 52}
    assert (send.max_tries, track.max_tries) == (1, 1)


async def test_outreach_does_nothing_without_preferences(settings: Settings) -> None:
    ctx = {
        "settings": settings.model_copy(update={"preferences_path": REPO_ROOT / "nope.yaml"}),
        "sessionmaker": None,
    }
    assert await outreach_jobs.send_outreach(ctx) == {}
    assert await outreach_jobs.track_outreach(ctx) == {}


@pytest.mark.db
async def test_due_email_without_gmail_tells_the_user(
    db: AsyncSession, settings: Settings, tmp_path: Path
) -> None:
    draft = await make_draft(db, status=OutreachStatus.SCHEDULED)
    draft.scheduled_for = datetime.now(UTC) - timedelta(minutes=1)
    await db.flush()
    prefs = tmp_path / "preferences.yaml"
    prefs.write_text("titles: [Engineer]\n")
    ctx = {
        "settings": settings.model_copy(update={"preferences_path": prefs, "secret_key": None}),
        "sessionmaker": async_sessionmaker(
            bind=db.bind, expire_on_commit=False, join_transaction_mode="create_savepoint"
        ),
    }

    result = await outreach_jobs.send_outreach(ctx)

    assert "from Settings in the dashboard" in result["blocked"]
    [note] = await db.scalars(
        select(Notification).where(Notification.kind == NotificationKind.OUTREACH_ATTENTION)
    )
    assert "Gmail isn't connected" in note.payload["reason"]
