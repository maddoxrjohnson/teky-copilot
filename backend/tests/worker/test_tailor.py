import uuid
from pathlib import Path
from typing import Any

import pytest

from teky.config import Settings, get_settings
from teky.db.models import ResumeVersion
from teky.domain.enums import ResumeMode
from teky.worker import applications as application_jobs
from teky.worker import main
from tests.resume.samples import small_master, write_master


@pytest.fixture(autouse=True)
def tailored(monkeypatch: pytest.MonkeyPatch) -> None:
    # The tailor job reads the application's resume mode first, and these tests have no database.
    async def mode(*args: object) -> ResumeMode:
        return ResumeMode.TAILORED

    monkeypatch.setattr(application_jobs, "resume_mode", mode)


def worker_ctx(settings: Settings, tmp_path: Path) -> dict[str, Any]:
    master = write_master(tmp_path / "master.yaml", small_master())
    return {
        "settings": settings.model_copy(update={"resume_path": master}),
        "sessionmaker": object(),
        "llm": object(),
        "redis": object(),
    }


async def test_tailor_hands_the_job_to_the_service(
    monkeypatch: pytest.MonkeyPatch, settings: Settings, tmp_path: Path
) -> None:
    ctx = worker_ctx(settings, tmp_path)
    application_id = uuid.uuid4()
    version = ResumeVersion(id=uuid.uuid4(), tex_source="tex")
    calls: list[tuple[object, uuid.UUID, dict[str, Any]]] = []

    async def fake_tailor(sessions: object, app_id: uuid.UUID, **kwargs: Any) -> ResumeVersion:
        calls.append((sessions, app_id, kwargs))
        return version

    monkeypatch.setattr(application_jobs, "tailor_application", fake_tailor)

    assert await application_jobs.tailor(ctx, str(application_id)) == str(version.id)
    assert calls == [
        (
            ctx["sessionmaker"],
            application_id,
            {
                "llm": ctx["llm"],
                "master": small_master(),
                "settings": ctx["settings"],
                "queue": ctx["redis"],
            },
        )
    ]


async def test_tailor_reports_a_failed_tailoring(
    monkeypatch: pytest.MonkeyPatch, settings: Settings, tmp_path: Path
) -> None:
    async def gives_up(*_: object, **__: object) -> None:
        return None

    monkeypatch.setattr(application_jobs, "tailor_application", gives_up)
    assert await application_jobs.tailor(worker_ctx(settings, tmp_path), str(uuid.uuid4())) is None


def test_tailor_is_registered_without_a_kept_result_and_outlasts_the_deadline() -> None:
    registered = {getattr(f, "name", None): f for f in main.WorkerSettings.functions}
    assert registered["tailor"].keep_result_s == 0
    assert registered["tailor"].timeout_s > get_settings().tailor_deadline
