import asyncio
import hashlib
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from teky.config import Settings
from teky.llm.base import LLMError, LLMNotConfigured, LLMUnavailable
from teky.llm.fake import FakeLLM
from teky.resume import importer
from teky.resume.importer import (
    GONE,
    NOT_SET_UP,
    TOO_SLOW,
    UNREACHABLE,
    UNREADABLE,
    ProfileDraft,
    import_lock,
    import_state_path,
    original_pdf,
    read_import_state,
    store_upload,
)
from teky.worker.main import WorkerSettings
from teky.worker.resume import import_resume
from tests.resume.samples import text_pdf
from tests.resume.test_importer import imported

LINES = ["Morgan Ellis", "morgan@example.com", "Acme Corp, Engineer", "Built the billing service"]
PROFILE = ProfileDraft.model_validate({"legal_name": {"first": "Morgan", "last": "Ellis"}})


@pytest.fixture
def uploaded(settings: Settings, tmp_path: Path) -> tuple[Settings, str]:
    # No master resume or profile anywhere: a new user has neither yet.
    fresh = settings.model_copy(
        update={
            "resume_path": tmp_path / "master.yaml",
            "profile_path": tmp_path / "profile.yaml",
            "demo": False,
        }
    )
    data = text_pdf(LINES)
    store_upload(fresh, data, datetime.now(UTC))
    return fresh, hashlib.sha256(data).hexdigest()


def ctx(settings: Settings, llm: FakeLLM) -> dict[str, Any]:
    return {"settings": settings, "llm": llm}


async def test_a_read_resume_is_ready_with_its_drafts(uploaded: tuple[Settings, str]) -> None:
    settings, sha = uploaded
    llm = FakeLLM({"ImportedResume": [imported()], "ProfileDraft": [PROFILE]})
    assert await import_resume(ctx(settings, llm), sha) == "ready"
    state = read_import_state(settings)
    assert state is not None
    assert state.status == "ready"
    assert state.master is not None
    assert state.master.contact.name == "Morgan Ellis"
    assert state.profile == PROFILE
    assert "Left out Analyst at Globex: it has no bullet points." in state.warnings
    assert "Morgan Ellis" in llm.calls[0].messages[0]["content"]
    assert not settings.resume_path.exists()
    assert not settings.profile_path.exists()


@pytest.mark.parametrize(
    ("error", "message"),
    [(LLMUnavailable("overloaded"), UNREACHABLE), (LLMError("bad answer"), UNREADABLE)],
)
async def test_a_model_error_fails_with_a_plain_message(
    uploaded: tuple[Settings, str], error: Exception, message: str
) -> None:
    settings, sha = uploaded
    llm = FakeLLM({"ImportedResume": [error], "ProfileDraft": [PROFILE]})
    assert await import_resume(ctx(settings, llm), sha) == "failed"
    state = read_import_state(settings)
    assert state is not None
    assert (state.status, state.error, state.master) == ("failed", message, None)


async def test_a_job_for_an_older_upload_writes_nothing(uploaded: tuple[Settings, str]) -> None:
    settings, old_sha = uploaded
    store_upload(settings, text_pdf(["Jordan Rivera", *LINES[1:]]), datetime.now(UTC))
    before = import_state_path(settings).read_bytes()
    llm = FakeLLM()
    assert await import_resume(ctx(settings, llm), old_sha) is None
    assert import_state_path(settings).read_bytes() == before
    assert llm.calls == []


async def test_an_upload_replaced_while_reading_keeps_the_newer_state(
    uploaded: tuple[Settings, str],
) -> None:
    settings, sha = uploaded

    def replaced_meanwhile(_: object) -> dict[str, Any]:
        store_upload(settings, text_pdf(["Jordan Rivera", *LINES[1:]]), datetime.now(UTC))
        return imported()

    llm = FakeLLM({"ImportedResume": [replaced_meanwhile], "ProfileDraft": [PROFILE]})
    assert await import_resume(ctx(settings, llm), sha) is None
    state = read_import_state(settings)
    assert state is not None
    assert (state.status, state.master) == ("reading", None)
    assert state.sha256 != sha


async def test_a_missing_pdf_fails_rather_than_staying_reading(
    uploaded: tuple[Settings, str],
) -> None:
    settings, sha = uploaded
    original_pdf(settings).unlink()
    assert await import_resume(ctx(settings, FakeLLM()), sha) == "failed"
    state = read_import_state(settings)
    assert state is not None
    assert (state.status, state.error) == ("failed", GONE)


async def test_a_missing_api_key_says_so(uploaded: tuple[Settings, str]) -> None:
    settings, sha = uploaded
    llm = FakeLLM({"ImportedResume": [LLMNotConfigured("no key")], "ProfileDraft": [PROFILE]})
    assert await import_resume(ctx(settings, llm), sha) == "failed"
    state = read_import_state(settings)
    assert state is not None
    assert state.error == NOT_SET_UP


class Hanging:
    async def structured(self, **_: Any) -> Any:
        await asyncio.Event().wait()


async def test_a_read_that_runs_too_long_fails(
    uploaded: tuple[Settings, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    settings, sha = uploaded
    monkeypatch.setattr(importer, "IMPORT_DEADLINE", 0.05)
    assert await import_resume({"settings": settings, "llm": Hanging()}, sha) == "failed"
    state = read_import_state(settings)
    assert state is not None
    assert (state.status, state.error) == ("failed", TOO_SLOW)


def test_the_job_gives_up_before_arq_cancels_it() -> None:
    (job,) = [f for f in WorkerSettings.functions if f.name == "import_resume"]
    assert job.timeout_s is not None
    assert job.timeout_s > importer.IMPORT_DEADLINE


async def test_the_result_waits_for_an_upload_in_progress(uploaded: tuple[Settings, str]) -> None:
    # The API and the worker are separate processes, so a thread lock alone wouldn't hold.
    settings, sha = uploaded
    llm = FakeLLM({"ImportedResume": [imported()], "ProfileDraft": [PROFILE]})
    with import_lock(settings):
        job = asyncio.create_task(import_resume(ctx(settings, llm), sha))
        await asyncio.sleep(0.3)
        assert not job.done()
        state = read_import_state(settings)
        assert state is not None
        assert state.status == "reading"
    assert await asyncio.wait_for(job, 5) == "ready"


def test_an_upload_waits_for_a_result_being_written(uploaded: tuple[Settings, str]) -> None:
    settings, _ = uploaded
    newer = text_pdf(["Jordan Rivera", *LINES[1:]])
    with import_lock(settings):
        writer = threading.Thread(target=store_upload, args=(settings, newer, datetime.now(UTC)))
        writer.start()
        writer.join(0.3)
        assert writer.is_alive()
        assert original_pdf(settings).read_bytes() != newer
    writer.join(5)
    assert original_pdf(settings).read_bytes() == newer
