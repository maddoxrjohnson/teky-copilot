from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import respx
from pydantic import SecretStr
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from teky.config import Settings
from teky.db.locks import Lock
from teky.db.models import Company
from teky.domain.enums import AtsProvider
from teky.llm.fake import FakeLLM
from teky.services import company_lists, watchlist
from teky.services.jobs import upsert_company
from teky.worker import discovery as discovery_jobs
from teky.worker import main
from tests.api.test_watchlist import mock_greenhouse_board


def test_boards_are_polled_hourly_at_minute_41() -> None:
    crons = {job.name: job for job in main.WorkerSettings.cron_jobs}
    poll = crons["cron:poll_boards"]
    assert poll.minute == 41
    assert poll.max_tries == 1
    assert poll.timeout_s == 900


def test_boards_are_searched_weekly_on_monday_morning() -> None:
    crons = {job.name: job for job in main.WorkerSettings.cron_jobs}
    search = crons["cron:search_boards"]
    assert (search.weekday, search.hour, search.minute) == ("mon", 6, 13)
    assert search.max_tries == 1


def test_adzuna_is_read_every_two_hours_at_minute_23() -> None:
    crons = {job.name: job for job in main.WorkerSettings.cron_jobs}
    feed = crons["cron:poll_adzuna"]
    assert (feed.hour, feed.minute) == (set(range(0, 24, 2)), 23)
    assert feed.max_tries == 1


async def test_adzuna_without_a_key_does_nothing(settings: Settings, tmp_path: Path) -> None:
    prefs = tmp_path / "preferences.yaml"
    prefs.write_text("titles: [Analyst]\n")
    # No session maker or client in the context: touching either would fail.
    ctx = {
        "settings": settings.model_copy(
            update={"preferences_path": prefs, "adzuna_app_id": "app-id", "adzuna_app_key": None}
        )
    }

    assert await discovery_jobs.poll_adzuna(ctx) == {}


async def test_adzuna_is_skipped_in_demo_mode_and_when_polling_is_off(
    settings: Settings, tmp_path: Path
) -> None:
    prefs = tmp_path / "preferences.yaml"
    prefs.write_text("titles: [Analyst]\ndiscovery:\n  poll_boards: false\n")
    keyed = settings.model_copy(
        update={"adzuna_app_id": "app-id", "adzuna_app_key": SecretStr("app-key")}
    )

    assert (
        await discovery_jobs.poll_adzuna({"settings": keyed.model_copy(update={"demo": True})})
        == {}
    )
    assert (
        await discovery_jobs.poll_adzuna(
            {"settings": keyed.model_copy(update={"preferences_path": prefs})}
        )
        == {}
    )


async def test_board_search_without_a_brave_key_does_nothing(
    settings: Settings, tmp_path: Path
) -> None:
    prefs = tmp_path / "preferences.yaml"
    prefs.write_text("titles: [Analyst]\n")
    # No session maker or client in the context: touching either would fail.
    ctx = {
        "settings": settings.model_copy(update={"preferences_path": prefs, "brave_api_key": None})
    }

    assert await discovery_jobs.search_boards(ctx) == {}


async def test_polling_is_skipped_in_demo_mode(settings: Settings) -> None:
    # No session maker in the context: touching the database would fail.
    ctx = {"settings": settings.model_copy(update={"demo": True})}

    assert await discovery_jobs.poll_boards(ctx) == {}


async def test_polling_is_skipped_when_turned_off(settings: Settings, tmp_path: Path) -> None:
    prefs = tmp_path / "preferences.yaml"
    prefs.write_text("titles: [Analyst]\ndiscovery:\n  poll_boards: false\n")
    ctx = {"settings": settings.model_copy(update={"preferences_path": prefs})}

    assert await discovery_jobs.poll_boards(ctx) == {}


@pytest.mark.db
async def test_preference_companies_are_added_before_polling(
    settings: Settings,
    tmp_path: Path,
    committed: async_sessionmaker[AsyncSession],
    respx_mock: respx.MockRouter,
) -> None:
    prefs = tmp_path / "preferences.yaml"
    prefs.write_text("titles: [Analyst]\ndiscovery:\n  companies: [Acme Robotics, Globex Corp]\n")
    async with committed() as session, session.begin():
        globex = await upsert_company(session, "Globex Corp")
        globex.watched = False
        globex.watch_source = "user"
    mock_greenhouse_board(respx_mock, "acmerobotics", "Acme Robotics")
    respx_mock.get("https://boards-api.greenhouse.io/v1/boards/acmerobotics/jobs").respond(
        200, json={"jobs": []}
    )
    fast = settings.model_copy(
        update={
            "preferences_path": prefs,
            "http_requests_per_second": 1000.0,
            "http_burst": 100,
        }
    )
    async with main.create_http_client(fast) as http:
        ctx = {"settings": fast, "sessionmaker": committed, "http": http, "llm": FakeLLM()}

        result = await discovery_jobs.poll_boards(ctx)

    assert result["boards"] == 1
    async with committed() as session:
        rows = {c.name: c for c in await session.scalars(select(Company))}
    assert rows["Acme Robotics"].watched is True
    assert rows["Acme Robotics"].board_polled_at is not None
    assert rows["Globex Corp"].watched is False


@pytest.mark.db
async def test_a_named_company_list_is_watched_before_polling(
    settings: Settings,
    tmp_path: Path,
    committed: async_sessionmaker[AsyncSession],
    respx_mock: respx.MockRouter,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        company_lists,
        "COMPANY_LISTS",
        {
            "implementation_partners": (
                company_lists.ListedFirm("Acme Robotics", AtsProvider.GREENHOUSE, "acmerobotics"),
            )
        },
    )
    prefs = tmp_path / "preferences.yaml"
    prefs.write_text("titles: [Analyst]\ndiscovery:\n  company_lists: [implementation_partners]\n")
    respx_mock.get("https://boards-api.greenhouse.io/v1/boards/acmerobotics/jobs").respond(
        200, json={"jobs": []}
    )
    fast = settings.model_copy(
        update={
            "preferences_path": prefs,
            "http_requests_per_second": 1000.0,
            "http_burst": 100,
        }
    )
    async with main.create_http_client(fast) as http:
        ctx = {"settings": fast, "sessionmaker": committed, "http": http, "llm": FakeLLM()}

        result = await discovery_jobs.poll_boards(ctx)

    assert result["boards"] == 1
    async with committed() as session:
        rows = {c.name: c for c in await session.scalars(select(Company))}
    assert rows["Acme Robotics"].watched is True
    assert rows["Acme Robotics"].watch_source == "company_list"


@pytest.mark.db
async def test_an_unknown_company_list_does_not_stop_polling(
    settings: Settings,
    tmp_path: Path,
    committed: async_sessionmaker[AsyncSession],
    respx_mock: respx.MockRouter,
) -> None:
    prefs = tmp_path / "preferences.yaml"
    prefs.write_text(
        "titles: [Analyst]\ndiscovery:\n  company_lists: [no_such_list]\n"
        "  companies: [Acme Robotics]\n"
    )
    mock_greenhouse_board(respx_mock, "acmerobotics", "Acme Robotics")
    respx_mock.get("https://boards-api.greenhouse.io/v1/boards/acmerobotics/jobs").respond(
        200, json={"jobs": []}
    )
    fast = settings.model_copy(
        update={
            "preferences_path": prefs,
            "http_requests_per_second": 1000.0,
            "http_burst": 100,
        }
    )
    async with main.create_http_client(fast) as http:
        ctx = {"settings": fast, "sessionmaker": committed, "http": http, "llm": FakeLLM()}

        result = await discovery_jobs.poll_boards(ctx)

    assert result["boards"] == 1


@pytest.mark.db
async def test_bad_preference_entry_does_not_stop_polling(
    settings: Settings,
    tmp_path: Path,
    committed: async_sessionmaker[AsyncSession],
    respx_mock: respx.MockRouter,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prefs = tmp_path / "preferences.yaml"
    prefs.write_text(
        "titles: [Analyst]\ndiscovery:\n  companies: ["
        + f"{'x' * 301}, Broken Co, Acme Robotics]\n"
    )
    mock_greenhouse_board(respx_mock, "acmerobotics", "Acme Robotics")
    respx_mock.get("https://boards-api.greenhouse.io/v1/boards/acmerobotics/jobs").respond(
        200, json={"jobs": []}
    )
    real = watchlist.watch_company

    async def flaky(*args: Any, **kwargs: Any) -> Company:
        if kwargs["name"] == "Broken Co":
            # Half-written work is in the session when this fails.
            await upsert_company(args[0], "Broken Co")
            raise RuntimeError("boom")
        return await real(*args, **kwargs)

    monkeypatch.setattr(watchlist, "watch_company", flaky)
    fast = settings.model_copy(
        update={
            "preferences_path": prefs,
            "http_requests_per_second": 1000.0,
            "http_burst": 100,
        }
    )
    async with main.create_http_client(fast) as http:
        ctx = {"settings": fast, "sessionmaker": committed, "http": http, "llm": FakeLLM()}

        result = await discovery_jobs.poll_boards(ctx)

    assert result["boards"] == 1
    async with committed() as session:
        names = {c.name for c in await session.scalars(select(Company))}
    assert names == {"Acme Robotics"}


@pytest.fixture
def keyed_ctx(
    settings: Settings, tmp_path: Path, committed: async_sessionmaker[AsyncSession]
) -> dict[str, Any]:
    prefs = tmp_path / "preferences.yaml"
    prefs.write_text("titles: [Analyst]\n")
    keyed = settings.model_copy(
        update={
            "preferences_path": prefs,
            "adzuna_app_id": "app-id",
            "adzuna_app_key": SecretStr("app-key"),
        }
    )
    return {"settings": keyed, "sessionmaker": committed, "http": None, "llm": None}


@pytest.fixture
def polled(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    # Stands in for every step that reaches the network, so a skip shows as no calls.
    calls: list[str] = []

    async def sync(*args: Any, **kwargs: Any) -> None:
        calls.append("sync")

    async def boards(*args: Any, **kwargs: Any) -> list[Any]:
        calls.append("boards")
        return []

    async def feed(*args: Any, **kwargs: Any) -> dict[str, int]:
        calls.append("adzuna")
        return {"new": 0}

    monkeypatch.setattr(watchlist, "sync_preference_companies", sync)
    monkeypatch.setattr(discovery_jobs.board_polling, "poll_due_boards", boards)
    monkeypatch.setattr(discovery_jobs.adzuna, "ingest", feed)
    return calls


def _slot(minutes_ago: int, name: str) -> str:
    slot = datetime.now(UTC) - timedelta(minutes=minutes_ago)
    return f"cron:{name}:{int(slot.timestamp() * 1000)}"


@pytest.mark.db
@pytest.mark.parametrize(
    ("job", "key", "ran"),
    [
        (discovery_jobs.poll_boards, Lock.POLL_BOARDS, ["sync", "boards"]),
        (discovery_jobs.poll_adzuna, Lock.POLL_ADZUNA, ["adzuna"]),
    ],
)
async def test_a_poll_is_skipped_while_another_one_runs(
    keyed_ctx: dict[str, Any],
    polled: list[str],
    job: Any,
    key: Lock,
    ran: list[str],
) -> None:
    ctx = keyed_ctx
    async with ctx["sessionmaker"].kw["bind"].connect() as other:
        assert await other.scalar(select(func.pg_try_advisory_lock(key)))
        try:
            assert await job(ctx) == {"skipped": 1}
        finally:
            await other.scalar(select(func.pg_advisory_unlock(key)))
    assert polled == []

    await job(ctx)
    assert polled == ran


@pytest.mark.db
@pytest.mark.parametrize(
    ("job", "name", "ran"),
    [
        (discovery_jobs.poll_boards, "poll_boards", ["sync", "boards"]),
        (discovery_jobs.poll_adzuna, "poll_adzuna", ["adzuna"]),
    ],
)
async def test_a_catch_up_slot_from_long_ago_is_skipped(
    keyed_ctx: dict[str, Any],
    polled: list[str],
    job: Any,
    name: str,
    ran: list[str],
) -> None:
    base = keyed_ctx
    assert await job({**base, "job_id": _slot(95, name)}) == {"skipped": 1}
    assert polled == []

    for job_id in [_slot(3, name), None, "manual", f"cron:{name}:soon"]:
        polled.clear()
        await job({**base, "job_id": job_id} if job_id else base)
        assert polled == ran, job_id

    # Queued on time, it only waited for a free worker.
    polled.clear()
    on_time = datetime.now(UTC) - timedelta(minutes=95)
    await job({**base, "job_id": _slot(95, name), "enqueue_time": on_time})
    assert polled == ran
