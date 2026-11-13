import uuid
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import pytest
import structlog.testing
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from teky.config import Settings
from teky.db.models import Event
from teky.domain.enums import EntityType, ResumeMode
from teky.worker import applications as application_jobs
from teky.worker import base as worker_base
from teky.worker import discovery as discovery_jobs
from teky.worker import main
from teky.worker import outreach as outreach_jobs
from tests.resume.samples import small_master, write_master


@pytest.fixture
def cap(monkeypatch: pytest.MonkeyPatch) -> structlog.testing.CapturingLogger:
    # Not capture_logs(): configure_logging caches the logger on first use, which hides it there.
    logger = structlog.testing.CapturingLogger()
    monkeypatch.setattr(worker_base, "log", logger)
    return logger


@pytest.fixture(autouse=True)
def tailored(monkeypatch: pytest.MonkeyPatch) -> None:
    # The tailor job reads the application's resume mode first, and these tests have no database.
    async def mode(*args: object) -> ResumeMode:
        return ResumeMode.TAILORED

    monkeypatch.setattr(application_jobs, "resume_mode", mode)


@pytest.fixture
def ready(settings: Settings, tmp_path: Path) -> Settings:
    # Preferences in place, so only the missing master can stop a job.
    prefs = tmp_path / "preferences.yaml"
    prefs.write_text("titles: [Analyst]\n")
    return settings.model_copy(
        update={
            "preferences_path": prefs,
            "resume_path": tmp_path / "master.yaml",
            "profile_path": tmp_path / "profile.yaml",
            "demo": False,
        }
    )


def _ctx(settings: Settings) -> dict[str, Any]:
    return {
        "settings": settings,
        "sessionmaker": object(),
        "llm": object(),
        "http": object(),
        "redis": object(),
    }


Job = Callable[[dict[str, Any]], Awaitable[Any]]
APP = str(uuid.uuid4())

# Each job, the service it would hand the master to, and what it returns having done nothing.
JOBS: list[tuple[str, Job, Any, str, Any]] = [
    (
        "tailor",
        lambda ctx: application_jobs.tailor(ctx, APP),
        application_jobs,
        "tailor_application",
        None,
    ),
    (
        "prepare",
        lambda ctx: application_jobs.prepare_application(ctx, APP),
        application_jobs.applying,
        "prepare_application",
        None,
    ),
    (
        "rescore",
        lambda ctx: discovery_jobs.rescore_job(ctx, APP),
        discovery_jobs,
        "rescore_described",
        {},
    ),
    (
        "outreach",
        outreach_jobs.track_outreach,
        outreach_jobs.outreach,
        "run_tracking",
        {},
    ),
    (
        "contacts",
        lambda ctx: outreach_jobs.discover_contacts(ctx, APP),
        outreach_jobs.contacts,
        "discover_contacts",
        0,
    ),
    (
        "suggest",
        lambda ctx: outreach_jobs.suggest_outreach(ctx, APP),
        outreach_jobs.suggestions,
        "suggest_outreach",
        0,
    ),
]


@pytest.mark.parametrize(("name", "job", "target", "service", "nothing"), JOBS)
async def test_a_job_without_a_master_logs_and_does_nothing(
    *,
    monkeypatch: pytest.MonkeyPatch,
    ready: Settings,
    cap: structlog.testing.CapturingLogger,
    name: str,
    job: Job,
    target: Any,
    service: str,
    nothing: Any,
) -> None:
    called: list[object] = []

    async def should_not_run(*args: object, **kwargs: object) -> object:
        called.append(args)
        raise AssertionError(f"{service} ran without a master")

    monkeypatch.setattr(target, service, should_not_run)

    result = await job(_ctx(ready))

    assert result == nothing
    assert type(result) is type(nothing)
    assert called == []
    [entry] = cap.calls
    assert (entry.method_name, entry.args) == ("error", (f"worker.{name}_no_master",))
    assert entry.kwargs["path"] == str(ready.resume_path)
    assert entry.kwargs["error"]


async def test_an_invalid_master_is_skipped_like_a_missing_one(
    monkeypatch: pytest.MonkeyPatch, ready: Settings, cap: structlog.testing.CapturingLogger
) -> None:
    async def should_not_run(*args: object, **kwargs: object) -> None:
        raise AssertionError("tailored without a master")

    monkeypatch.setattr(application_jobs, "tailor_application", should_not_run)
    broken = [
        b"contact: [not, a, mapping\n",
        b"experience: []\n",
        "name: Jos\u00e9\n".encode("latin-1"),
    ]
    for content in broken:
        ready.resume_path.write_bytes(content)
        assert await application_jobs.tailor(_ctx(ready), APP) is None
    assert [c.args for c in cap.calls] == [("worker.tailor_no_master",)] * 3


@pytest.mark.db
async def test_ingest_without_a_master_records_a_failed_run(
    monkeypatch: pytest.MonkeyPatch,
    committed: async_sessionmaker[AsyncSession],
    ready: Settings,
) -> None:
    async def should_not_run(*args: object, **kwargs: object) -> None:
        raise AssertionError("ingested without a master")

    monkeypatch.setattr(discovery_jobs, "run_ingestion", should_not_run)
    ctx = {**_ctx(ready), "sessionmaker": committed}

    payload = await discovery_jobs.ingest_now(ctx)

    assert payload["status"] == "failed"
    [error] = payload["errors"]
    assert error.startswith("setup: MasterResumeError: no master resume at ")
    async with committed() as session:
        runs = (
            await session.scalars(select(Event).where(Event.entity_type == EntityType.INGEST_RUN))
        ).all()
    assert [event.payload for event in runs] == [payload]


async def test_each_run_reads_the_master_as_it_is_now(
    monkeypatch: pytest.MonkeyPatch, ready: Settings
) -> None:
    given: list[Any] = []

    async def fake_tailor(*args: object, master: Any, **kwargs: object) -> None:
        given.append(master)

    monkeypatch.setattr(application_jobs, "tailor_application", fake_tailor)
    ctx = _ctx(ready)

    first = small_master()
    write_master(ready.resume_path, first)
    await application_jobs.tailor(ctx, APP)
    second = small_master(contact={"name": "Grace Hopper", "email": "grace@example.com"})
    write_master(ready.resume_path, second)
    await application_jobs.tailor(ctx, APP)

    assert given == [first, second]


async def test_the_worker_starts_without_a_master(
    monkeypatch: pytest.MonkeyPatch, settings: Settings, tmp_path: Path
) -> None:
    missing = settings.model_copy(
        update={"resume_path": tmp_path / "master.yaml", "worker_metrics_port": 0}
    )
    monkeypatch.setattr(main, "get_settings", lambda: missing)
    for name in ["configure_logging", "instrument_engine", "_serve_metrics"]:
        monkeypatch.setattr(main, name, lambda *args: None)
    monkeypatch.setattr(main, "configure_tracing", lambda *args: None)
    monkeypatch.setattr(main, "create_engine", lambda url: "engine")
    monkeypatch.setattr(main, "create_sessionmaker", lambda engine: "sessions")
    monkeypatch.setattr(main, "create_llm", lambda settings: "llm")
    monkeypatch.setattr(main, "create_http_client", lambda settings: "http")
    ctx: dict[str, Any] = {}

    await main.startup(ctx)

    assert "master" not in ctx
    assert ctx["settings"] is missing
