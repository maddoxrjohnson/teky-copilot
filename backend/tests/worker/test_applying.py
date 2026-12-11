import asyncio
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from arq import Retry
from pydantic import SecretStr
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from teky.config import REPO_ROOT, Settings, get_settings
from teky.db.models import Application
from teky.domain.applications import ApplicationStatus
from teky.domain.enums import ApplicationChannel
from teky.services import applying
from teky.worker import applications as application_jobs
from teky.worker import main
from tests.factories import make_application
from tests.fakes import FakeQueue
from tests.resume.samples import small_master, write_master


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
    assert await application_jobs.submit_application(
        ctx, "00000000-0000-0000-0000-000000000000"
    ) == ("not_configured")


@pytest.mark.db
async def test_the_sweep_queues_lost_work_and_hands_stuck_submits_to_a_person(
    db: AsyncSession, settings: Settings, tmp_path: Path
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
            update={
                "preferences_path": REPO_ROOT / "preferences.example.yaml",
                "resume_path": write_master(tmp_path / "master.yaml", small_master()),
            }
        ),
        "redis": queue,
        "sessionmaker": async_sessionmaker(
            bind=db.bind, expire_on_commit=False, join_transaction_mode="create_savepoint"
        ),
    }

    assert await application_jobs.sweep_applications(ctx) == {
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

    monkeypatch.setattr(application_jobs, "open_browser", open_browser)
    app = await make_application(db, status=ApplicationStatus.TAILORED)
    ctx = {
        "settings": settings.model_copy(
            update={"preferences_path": REPO_ROOT / "preferences.example.yaml"}
        ),
        "sessionmaker": async_sessionmaker(
            bind=db.bind, expire_on_commit=False, join_transaction_mode="create_savepoint"
        ),
    }

    assert await application_jobs.submit_application(ctx, str(app.id)) == "skipped"
    assert launched == []


@pytest.mark.parametrize("windows_chrome", [True, False])
async def test_a_hand_off_window_is_sized_by_the_users_screen(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, windows_chrome: bool
) -> None:
    # Their own Windows Chrome or a WSLg window, it's on their screen either way, so it never
    # gets the fixed viewport hidden runs use.
    sessions: list[dict[str, Any]] = []

    @asynccontextmanager
    async def browser(*_: Any, **__: Any) -> AsyncIterator[str]:
        yield "browser"

    @asynccontextmanager
    async def session(browser: str, *_: Any, **kwargs: Any) -> AsyncIterator[SimpleNamespace]:
        sessions.append(kwargs)
        yield SimpleNamespace(page=None)

    async def hand_off(_: Any, application_id: uuid.UUID, **kwargs: Any) -> Any:
        async with kwargs["open_window"](application_id):
            return applying.HandoffOutcome.CLOSED

    async def nothing(_: Any) -> None:
        return None

    monkeypatch.setattr(application_jobs.windows_chrome, "available", lambda: windows_chrome)
    monkeypatch.setattr(application_jobs.windows_chrome, "windows_chrome", browser)
    monkeypatch.setattr(application_jobs, "async_playwright", browser)
    monkeypatch.setattr(application_jobs, "open_browser", browser)
    monkeypatch.setattr(application_jobs.windows_chrome, "has_display", lambda: True)
    monkeypatch.setattr(application_jobs, "application_session", session)
    monkeypatch.setattr(application_jobs, "hide_window", nothing)
    monkeypatch.setattr(application_jobs.applying, "hand_off", hand_off)
    ctx = {"settings": settings, "sessionmaker": None}

    assert await application_jobs.handoff_application(ctx, str(uuid.uuid4())) == "closed"
    assert sessions == [{"trace": False, "shown": True}]


def account_store(ctx: dict[str, Any]) -> Any:
    return application_jobs._adapters(ctx).keywords["accounts"]


def test_workday_accounts_are_made_with_the_profile_email(settings: Settings) -> None:
    keyed = settings.model_copy(update={"secret_key": SecretStr("a long enough test key")})

    store = account_store({"settings": keyed, "sessionmaker": None})

    assert store.email == "jordan.rivera@example.com"


def test_a_set_ats_account_email_replaces_the_profile_email_even_without_a_profile(
    settings: Settings, tmp_path: Path
) -> None:
    keyed = settings.model_copy(
        update={
            "secret_key": SecretStr("a long enough test key"),
            "ats_account_email": "pat@example.com",
            "profile_path": tmp_path / "missing.yaml",
        }
    )

    store = account_store({"settings": keyed, "sessionmaker": None})

    assert store.email == "pat@example.com"


def test_oracle_gets_the_profile_email_and_ticks_terms_only_when_settings_allow(
    settings: Settings, tmp_path: Path
) -> None:
    keyed = settings.model_copy(update={"secret_key": SecretStr("a long enough test key")})

    adapters = application_jobs._adapters({"settings": keyed, "sessionmaker": None})

    assert adapters.keywords["email"] == "jordan.rivera@example.com"
    assert adapters.keywords["tick_terms_boxes"] is False

    prefs = tmp_path / "preferences.yaml"
    prefs.write_text(keyed.preferences_path.read_text() + "\ntick_terms_boxes: true\n")
    ticking = keyed.model_copy(update={"preferences_path": prefs})
    adapters = application_jobs._adapters({"settings": ticking, "sessionmaker": None})
    assert adapters.keywords["tick_terms_boxes"] is True


@pytest.fixture
def fake_prepare(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The prepare job with its browser and service stubbed; the list holds ids prepared."""
    prepared: list[str] = []

    @asynccontextmanager
    async def browsing(settings: Settings, kind: str) -> AsyncIterator[Any]:
        yield None

    async def prepare(sessionmaker: Any, app_id: uuid.UUID, **_: Any) -> Any:
        prepared.append(str(app_id))
        return SimpleNamespace(id=app_id)

    monkeypatch.setattr(application_jobs, "master_resume", lambda *_: object())
    monkeypatch.setattr(application_jobs, "_browsing", browsing)
    monkeypatch.setattr(application_jobs, "_adapters", lambda _: None)
    monkeypatch.setattr(application_jobs, "_verify_source", lambda _: None)
    monkeypatch.setattr(application_jobs.applying, "prepare_application", prepare)
    monkeypatch.setattr(application_jobs, "_preparing", set())
    return prepared


def prepare_ctx(settings: Settings, job_try: int = 1) -> dict[str, Any]:
    return {
        "settings": settings.model_copy(update={"prepare_slots": 2}),
        "sessionmaker": None,
        "llm": None,
        "job_try": job_try,
    }


async def test_a_prepare_with_every_slot_taken_comes_back_later(
    settings: Settings, fake_prepare: list[str]
) -> None:
    application_jobs._preparing.update({"a", "b"})

    with pytest.raises(Retry) as raised:
        await application_jobs.prepare_application(prepare_ctx(settings), str(uuid.uuid4()))

    assert 60_000 <= (raised.value.defer_score or 0) <= 120_000
    assert fake_prepare == []
    assert application_jobs._preparing == {"a", "b"}


async def test_a_prepare_on_its_last_try_runs_even_with_every_slot_taken(
    settings: Settings, fake_prepare: list[str]
) -> None:
    application_jobs._preparing.update({"a", "b"})
    app_id = str(uuid.uuid4())
    last = registered()["prepare_application"].max_tries

    assert await application_jobs.prepare_application(prepare_ctx(settings, last), app_id) == app_id
    assert fake_prepare == [app_id]

    with pytest.raises(Retry):
        await application_jobs.prepare_application(prepare_ctx(settings, last - 1), app_id)


async def test_a_prepare_with_a_free_slot_runs_and_frees_it(
    settings: Settings, fake_prepare: list[str]
) -> None:
    application_jobs._preparing.add("a")
    app_id = str(uuid.uuid4())

    assert await application_jobs.prepare_application(prepare_ctx(settings), app_id) == app_id
    assert fake_prepare == [app_id]
    assert application_jobs._preparing == {"a"}


@pytest.mark.parametrize("error", [RuntimeError("page died"), asyncio.CancelledError()])
async def test_a_prepare_frees_its_slot_when_it_fails_or_is_cancelled(
    settings: Settings,
    fake_prepare: list[str],
    monkeypatch: pytest.MonkeyPatch,
    error: BaseException,
) -> None:
    held: list[set[str]] = []

    async def prepare(sessionmaker: Any, app_id: uuid.UUID, **_: Any) -> Any:
        held.append(set(application_jobs._preparing))
        raise error

    monkeypatch.setattr(application_jobs.applying, "prepare_application", prepare)
    app_id = str(uuid.uuid4())

    with pytest.raises(type(error)):
        await application_jobs.prepare_application(prepare_ctx(settings), app_id)
    assert held == [{app_id}]
    assert application_jobs._preparing == set()


def test_a_days_batch_of_prepares_never_runs_out_of_tries() -> None:
    # Ten queued together with two slots: unluckily, one waits for the other nine, five rounds of
    # the longest prepare plus a freed slot sitting idle until a deferred job's timer (up to
    # 120 s) fires, deferred by at least a minute each time.
    rounds = -(-9 // 2)
    tries_needed = rounds * (main._APPLY_TIMEOUT + 120) // 60 + 1
    assert registered()["prepare_application"].max_tries > tries_needed
