from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import structlog.testing
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from teky.config import Settings
from teky.services import watchlist
from teky.services.ingestion import IngestionReport
from teky.services.notifications import DispatchReport
from teky.services.outreach import SendReport, TrackReport, tracking
from teky.worker import applications as application_jobs
from teky.worker import base as worker_base
from teky.worker import discovery as discovery_jobs
from teky.worker import main
from teky.worker import notifications as notification_jobs
from teky.worker import outreach as outreach_jobs
from tests.resume.samples import small_master, write_master


@dataclass(frozen=True)
class Late:
    after: timedelta
    skipped: Any
    # What the cron reaches when it does run, in order.
    ran: list[str]


INGEST_EVERY = 20

LATE = {
    "ingest": Late(timedelta(minutes=INGEST_EVERY), {"skipped": 1}, ["sleep", "ingest_now"]),
    "sweep_applications": Late(
        timedelta(minutes=10),
        {"skipped": 1},
        ["recover_stuck_submits", "due_for_prepare", "due_for_submit", "due_for_suggestions"],
    ),
    "send_outreach": Late(timedelta(minutes=5), {"skipped": 1}, ["open", "send_due_emails"]),
    "track_outreach": Late(
        timedelta(minutes=15),
        {"skipped": 1},
        [
            "recover_stuck_sends",
            "schedule_approved",
            "draft_due_check_ins",
            "open",
            "track_replies",
            "draft_due_follow_ups",
        ],
    ),
    "remind_gmail_expiry": Late(timedelta(minutes=60), False, ["queue_expiry_reminder"]),
    "confirm_applications": Late(
        timedelta(minutes=10), 0, ["awaiting_confirmation", "open", "confirm_by_email"]
    ),
    "import_outside_applications": Late(timedelta(minutes=60), 0, ["open", "import_from_email"]),
    "poll_boards": Late(
        timedelta(minutes=30), {"skipped": 1}, ["sync_preference_companies", "poll_due_boards"]
    ),
    "poll_adzuna": Late(timedelta(minutes=30), {"skipped": 1}, ["ingest"]),
    "poll_feeds": Late(timedelta(minutes=30), {"skipped": 1}, ["run_feeds"]),
    "search_boards": Late(
        timedelta(days=6), {"skipped": 1}, ["known_boards", "find_boards", "watch_searched_boards"]
    ),
}
# The digest job checks the hour itself, and a late slot must still send. Notifications
# shouldn't wait behind the replayed slots, and a slot with nothing due is one query.
NEVER_LATE = {"daily_digest", "dispatch_notifications"}

CRONS = {job.name.removeprefix("cron:"): job for job in main.WorkerSettings.cron_jobs}


def test_every_cron_has_a_lateness_rule() -> None:
    assert set(CRONS) == set(LATE) | NEVER_LATE


@pytest.fixture(autouse=True)
def fresh_log(monkeypatch: pytest.MonkeyPatch) -> None:
    # configure_logging caches the worker's logger on first use, which hides it from
    # capture_logs() once another test has set logging up again.
    for jobs in (worker_base, application_jobs, outreach_jobs, discovery_jobs):
        monkeypatch.setattr(jobs, "log", structlog.get_logger())


@pytest.fixture
def ctx(
    settings: Settings, tmp_path: Path, committed: async_sessionmaker[AsyncSession]
) -> dict[str, Any]:
    prefs = tmp_path / "preferences.yaml"
    prefs.write_text("titles: [Analyst]\ndiscovery:\n  feeds: [simplify_new_grad]\n")
    ready = settings.model_copy(
        update={
            "preferences_path": prefs,
            "resume_path": write_master(tmp_path / "master.yaml", small_master()),
            "ingest_interval_minutes": INGEST_EVERY,
            "adzuna_app_id": "app-id",
            "adzuna_app_key": SecretStr("app-key"),
            "brave_api_key": SecretStr("brave-key"),
        }
    )
    return {
        "settings": ready,
        "sessionmaker": committed,
        "redis": None,
        "http": None,
        "llm": None,
    }


@pytest.fixture
def worked(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    # Stands in for everything a cron does past its cheap gates, so a skip shows as no calls.
    calls: list[str] = []

    def step(name: str, result: Any) -> Any:
        async def run(*args: Any, **kwargs: Any) -> Any:
            calls.append(name)
            return result

        return run

    @asynccontextmanager
    async def opened(*args: Any, **kwargs: Any) -> AsyncIterator[object]:
        calls.append("open")
        yield object()

    steps: list[tuple[Any, str, Any]] = [
        (discovery_jobs.asyncio, "sleep", None),
        (discovery_jobs, "ingest_now", {}),
        (discovery_jobs, "run_ingestion", IngestionReport()),
        (application_jobs.applying, "recover_stuck_submits", []),
        (application_jobs.applying, "due_for_prepare", []),
        (application_jobs.applying, "due_for_submit", []),
        (outreach_jobs.suggestions, "due_for_suggestions", []),
        (notification_jobs, "has_due", True),
        (notification_jobs.notifications, "dispatch_notifications", DispatchReport()),
        (notification_jobs, "schedule_digest", True),
        (outreach_jobs.outreach, "send_due_emails", SendReport()),
        (tracking, "recover_stuck_sends", []),
        (tracking, "schedule_approved", []),
        (tracking, "draft_due_check_ins", []),
        (tracking, "track_replies", TrackReport()),
        (tracking, "draft_due_follow_ups", []),
        (notification_jobs, "queue_expiry_reminder", True),
        (application_jobs.confirmations, "awaiting_confirmation", True),
        (application_jobs.confirmations, "confirm_by_email", []),
        (application_jobs.outside_applications, "import_from_email", []),
        (watchlist, "sync_preference_companies", None),
        (discovery_jobs.board_polling, "poll_due_boards", []),
        (discovery_jobs.adzuna, "ingest", {"new": 0}),
        (discovery_jobs.feed_ingest, "run_feeds", []),
        (watchlist, "known_boards", set()),
        (watchlist, "find_boards", []),
        (watchlist, "watch_searched_boards", 0),
    ]
    for target, name, result in steps:
        monkeypatch.setattr(target, name, step(name, result))
    for jobs in (worker_base, outreach_jobs, discovery_jobs):
        monkeypatch.setattr(jobs, "open_gmail", opened)
    monkeypatch.setattr(notification_jobs, "open_notifier", opened)
    return calls


def _slot(age: timedelta, name: str) -> str:
    return f"cron:{name}:{int((datetime.now(UTC) - age).timestamp() * 1000)}"


@pytest.mark.db
@pytest.mark.parametrize("name", sorted(set(CRONS) - NEVER_LATE))
async def test_a_slot_missed_while_asleep_is_skipped(
    ctx: dict[str, Any], worked: list[str], name: str
) -> None:
    rule = LATE[name]
    job = CRONS[name].coroutine

    for age in [rule.after + timedelta(minutes=1), rule.after * 4]:
        with structlog.testing.capture_logs() as logs:
            result = await job({**ctx, "job_id": _slot(age, name)})
        assert result == rule.skipped
        assert type(result) is type(rule.skipped)
        assert worked == []
        assert logs == [
            {
                "event": f"worker.{name}_skipped",
                "log_level": "info",
                "reason": "late",
                "late_minutes": age // timedelta(minutes=1),
            }
        ]

    on_time = _slot(rule.after - timedelta(minutes=1), name)
    for job_id in [on_time, None, "manual", f"cron:{name}:soon"]:
        worked.clear()
        await job({**ctx, "job_id": job_id} if job_id else ctx)
        assert worked == rule.ran, job_id

    # Queued on time, it only waited for a free worker.
    worked.clear()
    age = rule.after * 4
    await job({**ctx, "job_id": _slot(age, name), "enqueue_time": datetime.now(UTC) - age})
    assert worked == rule.ran


@pytest.mark.db
async def test_a_late_digest_slot_still_sends(ctx: dict[str, Any], worked: list[str]) -> None:
    job = CRONS["daily_digest"].coroutine

    assert await job({**ctx, "job_id": _slot(timedelta(hours=9), "daily_digest")}) is True
    assert worked == ["schedule_digest"]


@pytest.mark.db
async def test_an_ingest_asked_for_by_hand_is_never_late(
    ctx: dict[str, Any], worked: list[str]
) -> None:
    job = next(f for f in main.WorkerSettings.functions if f.name == "ingest_now").coroutine

    payload = await job({**ctx, "job_id": _slot(timedelta(hours=9), "ingest")})

    assert payload["status"] == "finished"
    assert worked == ["open", "run_ingestion"]


@pytest.mark.db
async def test_a_late_notification_slot_still_sends(ctx: dict[str, Any], worked: list[str]) -> None:
    job = CRONS["dispatch_notifications"].coroutine

    result = await job({**ctx, "job_id": _slot(timedelta(hours=9), "dispatch_notifications")})

    assert result == {"sent": 0, "retrying": 0, "failed": 0}
    assert worked == ["has_due", "open", "dispatch_notifications"]
