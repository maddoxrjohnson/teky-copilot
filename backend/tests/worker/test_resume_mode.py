from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from teky.config import Settings
from teky.db.models import Application, ResumeVersion
from teky.domain.applications import ApplicationStatus
from teky.domain.enums import ResumeMode
from teky.llm.fake import FakeLLM
from teky.resume.importer import original_pdf
from teky.worker import applications as application_jobs
from tests.factories import make_application, make_job
from tests.fakes import FakeQueue
from tests.resume.samples import small_master, write_master

pytestmark = pytest.mark.db


@pytest.fixture
def isolated(settings: Settings, tmp_path: Path) -> Settings:
    (tmp_path / "resume").mkdir()
    return settings.model_copy(
        update={
            "preferences_path": tmp_path / "preferences.yaml",
            "resume_path": tmp_path / "resume" / "master.yaml",
            "artifacts_dir": tmp_path / "artifacts",
            "demo": False,
        }
    )


@pytest.fixture
def tailored(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    ran: list[str] = []

    async def fake_tailor(sessionmaker: object, application_id: object, **kwargs: Any) -> None:
        ran.append(str(application_id))

    monkeypatch.setattr(application_jobs, "tailor_application", fake_tailor)
    return ran


def _prefs(settings: Settings, mode: str | None) -> None:
    extra = f"resume_mode: {mode}\n" if mode else ""
    settings.preferences_path.write_text(f"titles: [Analyst]\n{extra}")


async def _app(db: AsyncSession, override: ResumeMode | None) -> Application:
    job = await make_job(db)
    app = await make_application(db, job, ApplicationStatus.MATCHED)
    app.resume_mode = override
    await db.flush()
    return app


def _ctx(db: AsyncSession, settings: Settings, llm: FakeLLM) -> dict[str, Any]:
    sessions = async_sessionmaker(
        bind=db.bind, expire_on_commit=False, join_transaction_mode="create_savepoint"
    )
    return {"settings": settings, "sessionmaker": sessions, "llm": llm, "redis": FakeQueue()}


async def test_an_as_is_override_beats_tailored_preferences(
    db: AsyncSession, isolated: Settings, tailored: list[str]
) -> None:
    _prefs(isolated, "tailored")
    original_pdf(isolated).write_bytes(b"%PDF-1.7\nuploaded\n%%EOF\n")
    app = await _app(db, ResumeMode.AS_IS)
    llm = FakeLLM()

    # No master resume exists, and as-is doesn't need one.
    version_id = await application_jobs.tailor(_ctx(db, isolated, llm), str(app.id))

    assert version_id is not None
    assert (await db.get_one(ResumeVersion, version_id)).original
    assert llm.calls == []
    assert tailored == []


async def test_a_tailored_override_beats_as_is_preferences(
    db: AsyncSession, isolated: Settings, tailored: list[str]
) -> None:
    _prefs(isolated, "as_is")
    write_master(isolated.resume_path, small_master())
    app = await _app(db, ResumeMode.TAILORED)

    await application_jobs.tailor(_ctx(db, isolated, FakeLLM()), str(app.id))

    assert tailored == [str(app.id)]


async def test_without_an_override_the_preferences_decide(
    db: AsyncSession, isolated: Settings, tailored: list[str]
) -> None:
    _prefs(isolated, "as_is")
    app = await _app(db, None)

    assert await application_jobs.tailor(_ctx(db, isolated, FakeLLM()), str(app.id)) is None

    assert tailored == []
    await db.refresh(app)
    assert app.status is ApplicationStatus.MATCHED


@pytest.mark.parametrize("prefs", [None, "resume_mode: sideways\n"])
async def test_missing_or_broken_preferences_tailor(
    db: AsyncSession, isolated: Settings, tailored: list[str], prefs: str | None
) -> None:
    if prefs is not None:
        isolated.preferences_path.write_text(f"titles: [Analyst]\n{prefs}")
    write_master(isolated.resume_path, small_master())
    app = await _app(db, None)

    await application_jobs.tailor(_ctx(db, isolated, FakeLLM()), str(app.id))

    assert tailored == [str(app.id)]
