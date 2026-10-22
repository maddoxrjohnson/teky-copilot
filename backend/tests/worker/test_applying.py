from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from teky.config import REPO_ROOT, Settings, get_settings
from teky.db.models import Application
from teky.domain.applications import ApplicationStatus
from teky.domain.enums import ApplicationChannel
from teky.worker import main
from tests.factories import make_application
from tests.fakes import FakeQueue


def registered() -> dict[str | None, Any]:
    return {getattr(f, "name", None): f for f in main.WorkerSettings.functions}


def test_apply_tasks_outlast_their_deadline_and_submit_runs_once() -> None:
    functions = registered()
    deadline = get_settings().apply_deadline
    assert functions["prepare_application"].timeout_s > deadline
    assert functions["submit_application"].timeout_s > deadline
    assert functions["submit_application"].max_tries == 1


def test_notifications_go_out_every_minute_and_the_digest_hourly() -> None:
    crons = {job.name: job for job in main.WorkerSettings.cron_jobs}
    assert crons["cron:dispatch_notifications"].minute is None
    assert crons["cron:daily_digest"].minute == 0
    assert crons["cron:sweep_applications"].minute == set(range(0, 60, 10))


async def test_submit_does_nothing_without_preferences(settings: Settings) -> None:
    ctx = {"settings": settings.model_copy(update={"preferences_path": REPO_ROOT / "nope.yaml"})}
    assert await main.submit_application(ctx, "00000000-0000-0000-0000-000000000000") == (
        "not_configured"
    )


@pytest.mark.db
async def test_the_sweep_queues_lost_work_and_hands_stuck_submits_to_a_person(
    db: AsyncSession, settings: Settings
) -> None:
    stale = await make_application(db, status=ApplicationStatus.TAILORED)
    fresh = await make_application(db, status=ApplicationStatus.TAILORED)
    copilot = await make_application(
        db, status=ApplicationStatus.APPROVED, channel=ApplicationChannel.COPILOT
    )
    approved = await make_application(db, status=ApplicationStatus.APPROVED)
    stuck = await make_application(db, status=ApplicationStatus.SUBMITTING)
    await db.execute(
        update(Application)
        .where(Application.id.in_([stale.id, stuck.id]))
        .values(updated_at=datetime.now(UTC) - timedelta(hours=1))
    )
    queue = FakeQueue()
    ctx = {
        "settings": settings.model_copy(
            update={"preferences_path": REPO_ROOT / "preferences.example.yaml"}
        ),
        "redis": queue,
        "sessionmaker": async_sessionmaker(
            bind=db.bind, expire_on_commit=False, join_transaction_mode="create_savepoint"
        ),
    }

    assert await main.sweep_applications(ctx) == {
        "prepare": 1,
        "submit": 1,
        "suggest": 2,
        "recovered": 1,
    }
    await db.refresh(stuck)
    assert stuck.status is ApplicationStatus.NEEDS_HUMAN
    assert set(queue.jobs) == {
        f"prepare:{stale.id}",
        f"submit:{approved.id}",
        f"suggest:{copilot.id}",
        f"suggest:{approved.id}",
    }
    assert f"prepare:{fresh.id}" not in queue.jobs
    assert f"submit:{copilot.id}" not in queue.jobs


@pytest.mark.db
async def test_a_skipped_submit_never_starts_a_browser(
    db: AsyncSession, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    launched: list[Settings] = []

    def open_browser(settings: Settings, **_: Any) -> Any:
        launched.append(settings)
        raise AssertionError("no browser for a submit with nothing to do")

    monkeypatch.setattr(main, "open_browser", open_browser)
    app = await make_application(db, status=ApplicationStatus.TAILORED)
    ctx = {
        "settings": settings.model_copy(
            update={"preferences_path": REPO_ROOT / "preferences.example.yaml"}
        ),
        "sessionmaker": async_sessionmaker(
            bind=db.bind, expire_on_commit=False, join_transaction_mode="create_savepoint"
        ),
    }

    assert await main.submit_application(ctx, str(app.id)) == "skipped"
    assert launched == []
