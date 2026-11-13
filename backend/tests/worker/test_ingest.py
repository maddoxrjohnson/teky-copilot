import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest
import structlog.testing
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from teky.config import Settings
from teky.db.models import Event, IngestedEmail, Job
from teky.domain.enums import EntityType
from teky.ingest.gmail import GmailAuthError
from teky.llm.fake import FakeLLM
from teky.services.ingestion import IngestionReport
from teky.services.scoring import FitScore
from teky.worker import base as worker_base
from teky.worker import discovery as discovery_jobs
from teky.worker import main
from tests.factories import make_job
from tests.fakes import FakeQueue
from tests.gmail_fakes import FakeGmail
from tests.resume.samples import small_master, write_master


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

    monkeypatch.setattr(discovery_jobs.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(discovery_jobs, "ingest_now", fake_now)
    ctx = {"settings": settings.model_copy(update={"ingest_jitter_seconds": 90.0})}

    await discovery_jobs.ingest(ctx)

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
    }

    payload = await discovery_jobs.ingest_now(ctx)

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
    monkeypatch.setattr(worker_base, "log", cap)
    assert await discovery_jobs.rescore_job(ctx, str(uuid.uuid4())) == {}
    [entry] = cap.calls
    assert (entry.method_name, entry.args) == ("error", ("worker.rescore_not_configured",))
    assert entry.kwargs["error"]


@pytest.mark.db
async def test_a_disconnected_gmail_does_not_stop_pending_jobs_being_scored(
    monkeypatch: pytest.MonkeyPatch,
    committed: async_sessionmaker[AsyncSession],
    settings: Settings,
    tmp_path: Path,
) -> None:
    @asynccontextmanager
    async def lapsed(*args: object) -> AsyncIterator[None]:
        raise GmailAuthError("token expired")
        yield

    monkeypatch.setattr(discovery_jobs, "open_gmail", lapsed)
    async with committed() as session, session.begin():
        await make_job(session, "Platform Engineer")
    prefs = tmp_path / "preferences.yaml"
    prefs.write_text("titles: [Platform Engineer]\n")
    master = write_master(tmp_path / "master.yaml", small_master())
    # No ATS knows the company.
    http = httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(404)))
    llm = FakeLLM({"FitScore": [FitScore(score=0.5, reasons=["fine"])]})
    ctx = {
        "settings": settings.model_copy(update={"preferences_path": prefs, "resume_path": master}),
        "sessionmaker": committed,
        "http": http,
        "llm": llm,
        "redis": FakeQueue(),
    }

    # Not capture_logs(): configure_logging caches the logger on first use, which hides it there.
    cap = structlog.testing.CapturingLogger()
    monkeypatch.setattr(discovery_jobs, "log", cap)
    payload = await discovery_jobs.ingest_now(ctx)
    await http.aclose()

    assert payload["status"] == "finished"
    assert payload["counts"]["scored"] == 1
    assert len(payload["errors"]) == 1
    assert payload["errors"][0].startswith("gmail: GmailAuthError: token expired")
    assert ("warning", ("worker.ingest_without_gmail",)) in [
        (call.method_name, call.args) for call in cap.calls
    ]
    async with committed() as session:
        job = await session.scalar(select(Job))
        runs = (
            await session.scalars(select(Event).where(Event.entity_type == EntityType.INGEST_RUN))
        ).all()
    assert job is not None
    assert job.fit_score == 0.5
    assert [event.payload for event in runs] == [payload]


@pytest.mark.db
@pytest.mark.parametrize("lapsed", [False, True])
async def test_alerts_skipped_when_off(
    monkeypatch: pytest.MonkeyPatch,
    committed: async_sessionmaker[AsyncSession],
    settings: Settings,
    tmp_path: Path,
    lapsed: bool,
) -> None:
    gmail = FakeGmail()
    opened: list[object] = []

    @asynccontextmanager
    async def fake_open(*args: object) -> AsyncIterator[FakeGmail]:
        opened.append(args)
        if lapsed:
            raise GmailAuthError("token expired")
        yield gmail

    monkeypatch.setattr(discovery_jobs, "open_gmail", fake_open)
    async with committed() as session, session.begin():
        await make_job(session, "Platform Engineer")
    prefs = tmp_path / "preferences.yaml"
    prefs.write_text("titles: [Platform Engineer]\ndiscovery:\n  alert_emails: false\n")
    master = write_master(tmp_path / "master.yaml", small_master())
    http = httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(404)))
    ctx = {
        "settings": settings.model_copy(update={"preferences_path": prefs, "resume_path": master}),
        "sessionmaker": committed,
        "http": http,
        "llm": FakeLLM({"FitScore": [FitScore(score=0.5, reasons=["fine"])]}),
        "redis": FakeQueue(),
    }

    payload = await discovery_jobs.ingest_now(ctx)
    await http.aclose()

    assert (opened, gmail.searches) == ([], [])
    assert (payload["status"], payload["errors"]) == ("finished", [])
    assert payload["alert_emails"] is False
    assert (payload["counts"]["emails_listed"], payload["counts"]["scored"]) == (0, 1)
    async with committed() as session:
        assert await session.scalar(select(func.count()).select_from(IngestedEmail)) == 0


@pytest.mark.db
async def test_a_demo_stays_a_failed_run_with_alert_emails_off(
    committed: async_sessionmaker[AsyncSession], settings: Settings, tmp_path: Path
) -> None:
    prefs = tmp_path / "preferences.yaml"
    prefs.write_text("titles: [Platform Engineer]\ndiscovery:\n  alert_emails: false\n")
    master = write_master(tmp_path / "master.yaml", small_master())
    ctx = {
        "settings": settings.model_copy(
            update={"preferences_path": prefs, "resume_path": master, "demo": True}
        ),
        "sessionmaker": committed,
    }

    payload = await discovery_jobs.ingest_now(ctx)

    assert payload["status"] == "failed"
    assert payload["errors"] == ["setup: GmailAuthError: demo mode never connects to Gmail"]
