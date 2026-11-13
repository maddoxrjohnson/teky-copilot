import uuid
from pathlib import Path
from typing import Any

import pytest
import structlog.testing
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from teky.config import Settings
from teky.resume.models import Education
from teky.services import contacts
from teky.worker import base as worker_base
from teky.worker import outreach as outreach_jobs
from tests.resume.samples import small_master, write_master

pytestmark = pytest.mark.db


async def test_discovery_gets_the_sessionmaker_and_the_users_school(
    monkeypatch: pytest.MonkeyPatch,
    committed: async_sessionmaker[AsyncSession],
    settings: Settings,
    tmp_path: Path,
) -> None:
    school = Education(
        school="Northfield State University", degree="B.S. Computer Science", end="2027"
    )
    master = small_master().model_copy(update={"education": [school]})
    calls: list[dict[str, Any]] = []

    async def fake_discover(
        sessions: async_sessionmaker[AsyncSession],
        company_id: uuid.UUID,
        application_id: uuid.UUID | None,
        **kw: Any,
    ) -> list[object]:
        # Discovery opens its own short transactions; none is held open around it.
        assert sessions is committed
        calls.append({"company_id": company_id, "application_id": application_id, **kw})
        return [object(), object()]

    monkeypatch.setattr(contacts, "discover_contacts", fake_discover)
    ctx = {
        "sessionmaker": committed,
        # No profile.yaml, so the school comes from the resume.
        "settings": settings.model_copy(
            update={
                "profile_path": settings.profile_path / "nope",
                "resume_path": write_master(tmp_path / "master.yaml", master),
            }
        ),
        "http": "h",
        "llm": "l",
    }
    company_id = uuid.uuid4()

    assert await outreach_jobs.discover_contacts(ctx, str(company_id)) == 2
    [call] = calls
    assert call["company_id"] == company_id
    assert call["application_id"] is None
    assert call["school"] == "Northfield State University"
    assert (call["http"], call["llm"]) == ("h", "l")


async def test_suggest_outreach_does_nothing_without_preferences(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx = {"settings": settings.model_copy(update={"preferences_path": tmp_path / "nope.yaml"})}
    # Not capture_logs(): configure_logging caches the logger on first use, which hides it there.
    cap = structlog.testing.CapturingLogger()
    monkeypatch.setattr(worker_base, "log", cap)
    assert await outreach_jobs.suggest_outreach(ctx, str(uuid.uuid4())) == 0
    [entry] = cap.calls
    assert (entry.method_name, entry.args) == ("error", ("worker.suggest_not_configured",))
    assert entry.kwargs["error"]
