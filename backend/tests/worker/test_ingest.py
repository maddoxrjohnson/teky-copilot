import uuid
from pathlib import Path
from typing import Any

import pytest
import structlog.testing
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from teky.config import Settings
from teky.db.models import Event
from teky.domain.enums import EntityType
from teky.services.ingestion import IngestionReport
from teky.worker import main
from tests.resume.samples import small_master


def test_ingest_runs_on_the_configured_interval() -> None:
    job = next(j for j in main.WorkerSettings.cron_jobs if j.name == "cron:ingest")
    assert job.name == "cron:ingest"
    assert job.minute == set(range(0, 60, main._settings.ingest_interval_minutes))
    assert "ingest_now" in {
        getattr(f, "name", getattr(f, "__name__", None)) for f in main.WorkerSettings.functions
    }


def test_the_interval_must_divide_the_hour() -> None:
    with pytest.raises(ValueError, match="must divide 60"):
        Settings(ingest_interval_minutes=25, _env_file=None)  # type: ignore[call-arg]


async def test_scheduled_runs_start_after_a_jitter(
    monkeypatch: pytest.MonkeyPatch, settings: Settings
) -> None:
    slept: list[float] = []
    ran: list[object] = []

    async def fake_sleep(seconds: float) -> None:
        slept.append(seconds)

    async def fake_now(ctx: dict[str, Any]) -> dict[str, Any]:
        ran.append(ctx)
        return {}

    monkeypatch.setattr(main.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(main, "ingest_now", fake_now)
    ctx = {"settings": settings.model_copy(update={"ingest_jitter_seconds": 90.0})}

    await main.ingest(ctx)

    assert len(slept) == 1
    assert 0 <= slept[0] <= 90.0
    assert ran == [ctx]


@pytest.mark.db
async def test_missing_preferences_are_recorded_as_a_failed_run(
    committed: async_sessionmaker[AsyncSession], settings: Settings, tmp_path: Path
) -> None:
    ctx = {
        "settings": settings.model_copy(update={"preferences_path": tmp_path / "missing.yaml"}),
        "sessionmaker": committed,
        "master": small_master(),
    }

    payload = await main.ingest_now(ctx)

    assert payload["status"] == "failed"
    assert "copy preferences.example.yaml" in payload["errors"][0]
    async with committed() as session:
        event = await session.scalar(
            select(Event).where(Event.entity_type == EntityType.INGEST_RUN)
        )
    assert event is not None
    assert event.payload == payload


def test_report_payload_is_json_ready() -> None:
    report = IngestionReport()
    report.finished_at = report.started_at
    payload = report.payload()
    assert payload["status"] == "finished"
    assert isinstance(payload["started_at"], str)
    assert payload["counts"]["applied"] == 0


def test_no_job_keeps_a_result_that_would_block_its_next_run() -> None:
    # A result under a job id stops the same id being queued again, failed runs included.
    assert main.WorkerSettings.keep_result == 0
    assert all(f.keep_result_s == 0 for f in main.WorkerSettings.functions)


async def test_rescore_job_does_nothing_without_preferences(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx = {"settings": settings.model_copy(update={"preferences_path": tmp_path / "nope.yaml"})}
    # Not capture_logs(): configure_logging caches the logger on first use, which hides it there.
    cap = structlog.testing.CapturingLogger()
    monkeypatch.setattr(main, "log", cap)
    assert await main.rescore_job(ctx, str(uuid.uuid4())) == {}
    [entry] = cap.calls
    assert (entry.method_name, entry.args) == ("error", ("worker.rescore_not_configured",))
    assert entry.kwargs["error"]
