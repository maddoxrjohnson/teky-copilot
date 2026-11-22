import asyncio
import hashlib
import io
import json
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, NoReturn

import httpx
import pytest
from pypdf import PdfReader, PdfWriter
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from teky.api.routes import resume as resume_routes
from teky.config import REPO_ROOT, Settings
from teky.db.models import Job, ResumeVersion
from teky.llm.base import LLM, LLMError, LLMNotConfigured, LLMUnavailable
from teky.llm.fake import FakeLLM, LLMCall
from teky.resume import importer
from teky.resume.importer import (
    MAX_PAGES,
    MAX_UPLOAD_BYTES,
    STUCK_AFTER,
    ImportState,
    ProfileDraft,
    import_state_path,
    original_pdf,
    read_import_state,
    store_upload,
)
from teky.resume.interview import RoleBullets, RoleQuestions
from teky.resume.models import MasterResume, TailoredSnapshot, load_master
from teky.resume.pdf import extract_text
from teky.resume.verify import RewriteVerdicts
from teky.storage.yaml_files import write_yaml
from tests.clients import client_with
from tests.factories import make_application, make_job
from tests.fakes import FakeQueue
from tests.resume.samples import blank_pdf, small_master, text_pdf, write_master

EXAMPLE = REPO_ROOT / "resume/example.yaml"


async def make_version(
    db: AsyncSession, pdf_path: Path | None = None, *, job: Job | None = None
) -> ResumeVersion:
    job = job or await make_job(db)
    version = ResumeVersion(
        job_id=job.id,
        tex_source=r"\documentclass{article}",
        pdf_path=str(pdf_path) if pdf_path else None,
        source_fact_ids=["exp.acme.1", "proj.engine.1"],
    )
    db.add(version)
    await db.flush()
    return version


@pytest.mark.db
async def test_get_resume_version(client: httpx.AsyncClient, db: AsyncSession) -> None:
    version = await make_version(db)
    resp = await client.get(f"/api/resume-versions/{version.id}")
    assert resp.status_code == 200
    body = resp.json()
    assert body["id"] == str(version.id)
    assert body["job_id"] == str(version.job_id)
    assert body["source_fact_ids"] == ["exp.acme.1", "proj.engine.1"]
    assert body["verified"] is False
    assert body["tailored"] is None
    assert "tex_source" not in body


SNAPSHOT = {
    "resume": {
        "job_id": None,
        "entries": [
            {"entry_id": "acme", "bullets": [{"fact_id": "exp.acme.1", "text": "Shipped"}]}
        ],
        "skills": {"Languages": ["Python"]},
    },
    "bullets": [
        {
            "entry_id": "acme",
            "fact_id": "exp.acme.1",
            "text": "Shipped",
            "fact_text": "Shipped the widget",
            "rewritten": True,
            "fallback_reason": None,
        }
    ],
    "dropped_fact_ids": ["exp.acme.2"],
    "dropped_entry_ids": [],
}


@pytest.mark.db
async def test_resume_version_includes_the_tailored_snapshot(
    client: httpx.AsyncClient, db: AsyncSession
) -> None:
    version = await make_version(db)
    version.tailored = SNAPSHOT
    await db.flush()
    resp = await client.get(f"/api/resume-versions/{version.id}")
    # Snapshots stored before the fit could cut extras or sections read back with nothing cut.
    expected = TailoredSnapshot.model_validate(SNAPSHOT).model_dump(mode="json")
    assert expected["dropped_sections"] == []
    assert resp.json()["tailored"] == expected


@pytest.mark.db
async def test_list_resume_versions_for_an_application(
    client: httpx.AsyncClient, db: AsyncSession
) -> None:
    app = await make_application(db, resume=False)
    job = await db.get_one(Job, app.job_id)
    older = await make_version(db, job=job)
    newer = await make_version(db, job=job)
    await db.execute(
        update(ResumeVersion)
        .where(ResumeVersion.id == older.id)
        .values(created_at=datetime.now(UTC) - timedelta(hours=1))
    )
    await make_version(db)

    async def listed(**params: str) -> list[str]:
        resp = await client.get("/api/resume-versions", params=params)
        assert resp.status_code == 200
        return [v["id"] for v in resp.json()["items"]]

    expected = [str(newer.id), str(older.id)]
    assert await listed(application_id=str(app.id)) == expected
    assert await listed(job_id=str(job.id)) == expected
    assert len(await listed()) == 3


@pytest.mark.db
async def test_list_resume_versions_for_a_missing_application(client: httpx.AsyncClient) -> None:
    resp = await client.get("/api/resume-versions", params={"application_id": str(uuid.uuid4())})
    assert resp.status_code == 404


@pytest.mark.db
async def test_get_resume_version_not_found(client: httpx.AsyncClient) -> None:
    resp = await client.get(f"/api/resume-versions/{uuid.uuid4()}")
    assert resp.status_code == 404


@pytest.mark.db
async def test_resume_pdf_is_served_inline(
    client: httpx.AsyncClient, db: AsyncSession, tmp_path: Path
) -> None:
    pdf = blank_pdf(tmp_path / "resume.pdf", pages=1)
    version = await make_version(db, pdf)
    resp = await client.get(f"/api/resume-versions/{version.id}/pdf")
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "application/pdf"
    assert resp.headers["content-disposition"].startswith("inline")
    assert resp.content == pdf.read_bytes()


@pytest.mark.db
@pytest.mark.parametrize("compiled", [False, True])
async def test_resume_pdf_missing(
    client: httpx.AsyncClient, db: AsyncSession, tmp_path: Path, compiled: bool
) -> None:
    version = await make_version(db, tmp_path / "gone.pdf" if compiled else None)
    resp = await client.get(f"/api/resume-versions/{version.id}/pdf")
    assert resp.status_code == 404
    assert resp.json()["code"] == "not_found"


@pytest.mark.db
async def test_resume_pdf_for_missing_version(client: httpx.AsyncClient) -> None:
    resp = await client.get(f"/api/resume-versions/{uuid.uuid4()}/pdf")
    assert resp.status_code == 404


async def test_master_resume(settings: Settings) -> None:
    async with client_with(settings.model_copy(update={"resume_path": EXAMPLE})) as c:
        resp = await c.get("/api/resume/master")
    assert resp.status_code == 200
    assert MasterResume.model_validate(resp.json()) == load_master(EXAMPLE)


async def test_master_resume_missing(settings: Settings, tmp_path: Path) -> None:
    missing = settings.model_copy(update={"resume_path": tmp_path / "master.yaml"})
    async with client_with(missing) as c:
        resp = await c.get("/api/resume/master")
    assert resp.status_code == 404
    assert resp.json()["code"] == "not_found"


RESUME_LINES = [
    "Morgan Ellis",
    "morgan@example.com",
    "Acme Corp, Engineer, 2021 to Present",
    "Built the billing service used by every team",
]


@pytest.fixture
def resume_dir(settings: Settings, tmp_path: Path) -> Settings:
    return settings.model_copy(update={"resume_path": tmp_path / "master.yaml", "demo": False})


async def upload(
    settings: Settings, data: bytes, queue: FakeQueue | None = None, **kwargs: Any
) -> httpx.Response:
    async with client_with(settings, queue) as c:
        return await c.post(
            "/api/resume/upload", files={"file": ("resume.pdf", data, "application/pdf")}, **kwargs
        )


async def test_an_upload_is_stored_and_queued_for_reading(resume_dir: Settings) -> None:
    data = text_pdf(RESUME_LINES)
    queue = FakeQueue()
    resp = await upload(resume_dir, data, queue)
    assert resp.status_code == 202
    assert resp.headers["cache-control"] == "no-store"
    body = resp.json()
    assert body["status"] == "reading"
    assert body["master"] is None
    pdf = original_pdf(resume_dir)
    assert pdf.read_bytes() == data
    assert pdf.stat().st_mode & 0o777 == 0o600
    sha = hashlib.sha256(data).hexdigest()
    state = read_import_state(resume_dir)
    assert state is not None
    assert (state.status, state.sha256) == ("reading", sha)
    assert queue.jobs == {f"import_resume:{sha}": ("import_resume", (sha,))}
    # Nothing is saved as the master until it is confirmed.
    assert not resume_dir.resume_path.exists()


async def test_an_upload_makes_the_resume_folder_when_it_is_missing(
    settings: Settings, tmp_path: Path
) -> None:
    # A fresh install (or deploy/fresh-start.sh) has no resume folder until the first upload.
    fresh = settings.model_copy(
        update={"resume_path": tmp_path / "resume" / "master.yaml", "demo": False}
    )
    data = text_pdf(RESUME_LINES)
    resp = await upload(fresh, data, FakeQueue())
    assert resp.status_code == 202
    assert original_pdf(fresh).read_bytes() == data


def previous_upload(settings: Settings) -> tuple[bytes, bytes]:
    old = text_pdf(["Jordan Rivera", *RESUME_LINES[1:]])
    store_upload(settings, old, datetime.now(UTC))
    return original_pdf(settings).read_bytes(), import_state_path(settings).read_bytes()


BOUNDARY = "teky-test-boundary"
MB = 1024 * 1024


class StreamedForm:
    """A multipart body of `megabytes` MB sent a megabyte at a time, counting what was read."""

    def __init__(self, megabytes: int) -> None:
        self.megabytes = megabytes
        self.sent = 0

    @property
    def length(self) -> int:
        return len(self.head) + self.megabytes * MB + len(self.tail)

    head = (
        f'--{BOUNDARY}\r\nContent-Disposition: form-data; name="file"; '
        'filename="resume.pdf"\r\nContent-Type: application/pdf\r\n\r\n'
    ).encode()
    tail = f"\r\n--{BOUNDARY}--\r\n".encode()

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield self.head
        for _ in range(self.megabytes):
            self.sent += 1
            yield b"0" * MB
        yield self.tail


async def post_streamed(
    settings: Settings, form: StreamedForm, headers: dict[str, str]
) -> httpx.Response:
    async with client_with(settings) as c:
        return await c.post(
            "/api/resume/upload",
            content=form,
            headers={"Content-Type": f"multipart/form-data; boundary={BOUNDARY}", **headers},
        )


async def test_a_body_over_the_limit_is_refused_before_it_is_read(resume_dir: Settings) -> None:
    before = previous_upload(resume_dir)
    form = StreamedForm(8)
    resp = await post_streamed(resume_dir, form, {"Content-Length": str(form.length)})
    assert resp.status_code == 413
    assert resp.json()["code"] == "too_large"
    assert form.sent == 0
    assert (original_pdf(resume_dir).read_bytes(), import_state_path(resume_dir).read_bytes()) == (
        before
    )


async def test_a_body_with_no_length_is_cut_off_at_the_limit(resume_dir: Settings) -> None:
    form = StreamedForm(12)
    resp = await post_streamed(resume_dir, form, {})
    assert "content-length" not in resp.request.headers
    assert resp.status_code == 413
    # Stopped a little past 5 MB, not after the whole body.
    assert form.sent <= MAX_UPLOAD_BYTES // MB + 1
    assert not original_pdf(resume_dir).exists()


async def test_a_file_just_over_the_limit_is_refused(resume_dir: Settings) -> None:
    # Fits under the body allowance for the form's own bytes, but not as a file.
    resp = await upload(resume_dir, b"%PDF-" + b"0" * MAX_UPLOAD_BYTES)
    assert resp.status_code == 413
    assert resp.json()["code"] == "too_large"


@pytest.mark.parametrize("data", [b"just some text", b"%PDF-1.4\nnot really a pdf"])
async def test_something_other_than_a_pdf_is_refused(resume_dir: Settings, data: bytes) -> None:
    resp = await upload(resume_dir, data)
    assert resp.status_code == 422
    assert resp.json()["code"] == "not_pdf"
    assert not original_pdf(resume_dir).exists()


async def test_a_long_pdf_is_refused(resume_dir: Settings) -> None:
    resp = await upload(resume_dir, text_pdf(RESUME_LINES, pages=MAX_PAGES + 1))
    assert resp.status_code == 422
    assert resp.json()["code"] == "too_long"


async def test_a_pdf_with_no_text_is_refused_and_the_last_upload_kept(
    resume_dir: Settings,
) -> None:
    before = previous_upload(resume_dir)
    queue = FakeQueue()
    resp = await upload(resume_dir, text_pdf([]), queue)
    assert resp.status_code == 422
    assert resp.json() == {
        "detail": "This PDF has no text; export it from Word as a PDF and upload that.",
        "code": "no_text",
    }
    assert (original_pdf(resume_dir).read_bytes(), import_state_path(resume_dir).read_bytes()) == (
        before
    )
    assert queue.jobs == {}


async def test_the_demo_takes_no_upload(resume_dir: Settings) -> None:
    demo = resume_dir.model_copy(update={"demo": True})
    resp = await upload(demo, text_pdf(RESUME_LINES))
    assert resp.status_code == 409
    assert not original_pdf(demo).exists()


async def test_the_import_is_none_before_any_upload(resume_dir: Settings) -> None:
    async with client_with(resume_dir) as c:
        resp = await c.get("/api/resume/import")
    assert resp.status_code == 200
    assert resp.headers["cache-control"] == "no-store"
    assert resp.json()["status"] == "none"


async def test_a_ready_import_carries_its_drafts(resume_dir: Settings) -> None:
    master = small_master()
    profile = ProfileDraft.model_validate({"legal_name": {"first": "Morgan", "last": "Ellis"}})
    write_yaml(
        import_state_path(resume_dir),
        ImportState(
            status="ready",
            sha256="a" * 64,
            uploaded_at=datetime.now(UTC),
            master=master,
            profile=profile,
            warnings=["Left out Analyst at Globex: it has no bullet points."],
        ),
    )
    async with client_with(resume_dir) as c:
        body = (await c.get("/api/resume/import")).json()
    assert body["status"] == "ready"
    assert MasterResume.model_validate(body["master"]) == master
    assert ProfileDraft.model_validate(body["profile"]) == profile
    assert body["warnings"] == ["Left out Analyst at Globex: it has no bullet points."]
    assert body["confirmed"] is False
    assert "sha256" not in body


def ready_import(settings: Settings, **fields: Any) -> None:
    state = ImportState(
        status="ready", sha256="a" * 64, uploaded_at=datetime.now(UTC), master=small_master()
    )
    write_yaml(import_state_path(settings), state.model_copy(update=fields))


def reviewed(state: ImportState) -> dict[str, str]:
    return {"reviewed_upload": state.uploaded_at.isoformat()}


async def test_saving_the_reviewed_draft_confirms_its_import(resume_dir: Settings) -> None:
    ready_import(resume_dir)
    state = read_import_state(resume_dir)
    assert state is not None
    async with client_with(resume_dir) as c:
        resp = await c.put(
            "/api/resume/master",
            json=small_master().model_dump(mode="json"),
            params=reviewed(state),
        )
        body = (await c.get("/api/resume/import")).json()
    assert resp.status_code == 200
    assert body["confirmed"] is True
    state = read_import_state(resume_dir)
    assert state is not None
    assert (state.status, state.confirmed) == ("ready", True)


async def test_saving_without_naming_the_upload_confirms_nothing(resume_dir: Settings) -> None:
    ready_import(resume_dir)
    async with client_with(resume_dir) as c:
        resp = await c.put("/api/resume/master", json=small_master().model_dump(mode="json"))
    assert resp.status_code == 200
    state = read_import_state(resume_dir)
    assert state is not None
    assert state.confirmed is False


async def test_saving_an_older_review_leaves_a_newer_upload_unconfirmed(
    resume_dir: Settings,
) -> None:
    # One tab reviews an upload while another replaces it with a newer one.
    ready_import(resume_dir)
    older = read_import_state(resume_dir)
    assert older is not None
    ready_import(resume_dir, sha256="b" * 64, uploaded_at=older.uploaded_at + timedelta(minutes=1))
    async with client_with(resume_dir) as c:
        await c.put(
            "/api/resume/master",
            json=small_master().model_dump(mode="json"),
            params=reviewed(older),
        )
    state = read_import_state(resume_dir)
    assert state is not None
    assert (state.sha256, state.confirmed) == ("b" * 64, False)


async def test_saving_the_master_leaves_an_unfinished_read_unconfirmed(
    resume_dir: Settings,
) -> None:
    ready_import(resume_dir, status="reading", master=None)
    state = read_import_state(resume_dir)
    assert state is not None
    async with client_with(resume_dir) as c:
        await c.put(
            "/api/resume/master",
            json=small_master().model_dump(mode="json"),
            params=reviewed(state),
        )
    state = read_import_state(resume_dir)
    assert state is not None
    assert (state.status, state.confirmed) == ("reading", False)


async def test_a_new_upload_needs_confirming_again(resume_dir: Settings) -> None:
    ready_import(resume_dir, confirmed=True)
    resp = await upload(resume_dir, text_pdf(RESUME_LINES))
    assert resp.json()["confirmed"] is False
    state = read_import_state(resume_dir)
    assert state is not None
    assert state.confirmed is False


async def test_an_import_saved_before_confirming_existed_still_reads(
    resume_dir: Settings,
) -> None:
    import_state_path(resume_dir).write_text(
        f"status: failed\nsha256: {'a' * 64}\nuploaded_at: 2026-11-01T00:00:00Z\nerror: nope\n",
        encoding="utf-8",
    )
    async with client_with(resume_dir) as c:
        body = (await c.get("/api/resume/import")).json()
    assert (body["status"], body["confirmed"]) == ("failed", False)


async def test_saving_the_master_writes_it(resume_dir: Settings) -> None:
    master = small_master()
    async with client_with(resume_dir) as c:
        resp = await c.put("/api/resume/master", json=master.model_dump(mode="json"))
    assert resp.status_code == 200
    assert load_master(resume_dir.resume_path) == master


async def test_saving_the_master_makes_the_resume_folder_when_it_is_missing(
    settings: Settings, tmp_path: Path
) -> None:
    fresh = settings.model_copy(
        update={"resume_path": tmp_path / "resume" / "master.yaml", "demo": False}
    )
    master = small_master()
    async with client_with(fresh) as c:
        resp = await c.put("/api/resume/master", json=master.model_dump(mode="json"))
    assert resp.status_code == 200
    assert load_master(fresh.resume_path) == master


async def test_an_invalid_master_leaves_the_file_alone(resume_dir: Settings) -> None:
    write_master(resume_dir.resume_path, small_master())
    before = resume_dir.resume_path.read_bytes()
    body = small_master().model_dump(mode="json")
    body["experience"][0]["bullets"] = []
    async with client_with(resume_dir) as c:
        resp = await c.put("/api/resume/master", json=body)
        demo = resume_dir.model_copy(update={"demo": True})
    async with client_with(demo) as c:
        refused = await c.put("/api/resume/master", json=small_master().model_dump(mode="json"))
    assert resp.status_code == 422
    assert refused.status_code == 409
    assert resume_dir.resume_path.read_bytes() == before


def encrypted_pdf(**passwords: str) -> bytes:
    reader = PdfReader(io.BytesIO(text_pdf(RESUME_LINES)))
    writer = PdfWriter(clone_from=reader)
    writer.encrypt(algorithm="AES-128", **passwords)
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


async def test_a_pdf_locked_only_against_editing_is_read(resume_dir: Settings) -> None:
    data = encrypted_pdf(user_password="", owner_password="owner-secret")
    resp = await upload(resume_dir, data)
    assert resp.status_code == 202
    assert "Morgan Ellis" in extract_text(original_pdf(resume_dir))


async def test_a_pdf_that_needs_a_password_to_open_is_refused(resume_dir: Settings) -> None:
    data = encrypted_pdf(user_password="open-secret", owner_password="owner-secret")
    resp = await upload(resume_dir, data)
    assert resp.status_code == 422
    assert resp.json()["code"] == "not_pdf"


async def test_a_pdf_that_breaks_the_reader_is_refused(
    resume_dir: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*_: object, **__: object) -> None:
        raise RecursionError("deeply nested objects")

    monkeypatch.setattr(importer, "PdfReader", broken)
    resp = await upload(resume_dir, text_pdf(RESUME_LINES))
    assert resp.status_code == 422
    assert resp.json()["code"] == "not_pdf"


@pytest.mark.parametrize(
    "extra",
    [
        {"data": {"note": "hello"}},
        {"files": [("file", ("a.pdf", b"%PDF-", "application/pdf"))] * 2},
    ],
)
async def test_anything_but_one_file_is_refused(
    resume_dir: Settings, extra: dict[str, Any]
) -> None:
    files = extra.get("files") or {
        "file": ("resume.pdf", text_pdf(RESUME_LINES), "application/pdf")
    }
    async with client_with(resume_dir) as c:
        resp = await c.post("/api/resume/upload", files=files, data=extra.get("data"))
    assert resp.status_code == 400
    assert not original_pdf(resume_dir).exists()


async def test_a_form_without_the_file_is_refused(resume_dir: Settings) -> None:
    async with client_with(resume_dir) as c:
        resp = await c.post(
            "/api/resume/upload",
            files={"resume": ("resume.pdf", text_pdf(RESUME_LINES), "application/pdf")},
        )
    assert resp.status_code == 422
    assert not original_pdf(resume_dir).exists()


class DownQueue(FakeQueue):
    async def enqueue_job(self, function: str, *args: Any, _job_id: str | None = None) -> None:
        raise ConnectionError("redis is down")


async def test_an_upload_that_cannot_be_queued_fails_instead_of_reading_forever(
    resume_dir: Settings,
) -> None:
    resp = await upload(resume_dir, text_pdf(RESUME_LINES), DownQueue())
    assert resp.status_code == 503
    state = read_import_state(resume_dir)
    assert state is not None
    assert state.status == "failed"
    assert state.error


async def test_a_read_stuck_for_too_long_shows_as_failed(resume_dir: Settings) -> None:
    long_ago = datetime.now(UTC) - STUCK_AFTER - timedelta(minutes=1)
    store_upload(resume_dir, text_pdf(RESUME_LINES), long_ago)
    async with client_with(resume_dir) as c:
        body = (await c.get("/api/resume/import")).json()
    assert body["status"] == "failed"
    assert body["error"]
    store_upload(resume_dir, text_pdf(RESUME_LINES), datetime.now(UTC))
    async with client_with(resume_dir) as c:
        assert (await c.get("/api/resume/import")).json()["status"] == "reading"


ROLE_ANSWERS = {
    "answers": [
        {
            "question": "What did you build?",
            "answer": "I built an internal dashboard in React that showed deploy status.",
        }
    ]
}
DASHBOARD = "Built an internal React dashboard that showed deploy status"


@pytest.fixture
def example_master(settings: Settings) -> Settings:
    # Nothing here writes the master, so the example file is safe to point at.
    return settings.model_copy(update={"resume_path": EXAMPLE, "demo": False})


async def post_role(
    settings: Settings, llm: LLM, path: str, body: object, role: str = "cobalt"
) -> httpx.Response:
    async with client_with(settings, llm=llm) as c:
        return await c.post(f"/api/resume/master/roles/{role}/{path}", json=body)


def judge_all(call: LLMCall) -> dict[str, object]:
    items = json.loads(call.messages[0]["content"])
    verdict = {"supported": True, "problem": "none", "explanation": "backed by the answers"}
    return {"verdicts": [{"fact_id": item["fact_id"], **verdict} for item in items]}


async def test_role_questions(example_master: Settings) -> None:
    llm = FakeLLM({"RoleQuestions": [RoleQuestions(questions=["What tools did you use?"])]})
    resp = await post_role(example_master, llm, "questions", {"answers": []})
    assert resp.status_code == 200
    assert resp.json() == {"questions": ["What tools did you use?"]}
    assert llm.calls[0].model == example_master.llm_model_fast


async def test_role_bullets(example_master: Settings) -> None:
    llm = FakeLLM()
    llm.add(RoleBullets, RoleBullets(bullets=[DASHBOARD, "Led a team of 5 on the dashboard"]))
    llm.add(RewriteVerdicts, judge_all)
    resp = await post_role(example_master, llm, "bullets", ROLE_ANSWERS)
    assert resp.status_code == 200
    body = resp.json()
    assert body["bullets"] == [DASHBOARD]
    [dropped] = body["dropped"]
    assert dropped["text"] == "Led a team of 5 on the dashboard"
    assert "numbers not in your answers: 5" in dropped["reason"]
    assert {call.model for call in llm.calls} == {example_master.llm_model_smart}
    assert load_master(EXAMPLE) == load_master(example_master.resume_path)


@pytest.mark.parametrize("path", ["questions", "bullets"])
async def test_role_interview_for_an_unknown_role(example_master: Settings, path: str) -> None:
    resp = await post_role(example_master, FakeLLM(), path, ROLE_ANSWERS, role="nope")
    assert resp.status_code == 404


@pytest.mark.parametrize("path", ["questions", "bullets"])
async def test_role_interview_is_refused_in_the_demo(example_master: Settings, path: str) -> None:
    demo = example_master.model_copy(update={"demo": True})
    resp = await post_role(demo, FakeLLM(), path, ROLE_ANSWERS)
    assert resp.status_code == 409


def answers(n: int, question: str = "Q?", answer: str = "A.") -> dict[str, object]:
    return {"answers": [{"question": question, "answer": answer}] * n}


@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("questions", answers(21)),
        ("questions", answers(1, question="q" * 501)),
        ("questions", answers(1, answer="a" * 2001)),
        ("questions", {"answers": [], "extra": 1}),
        ("questions", {"answers": [{"question": "Q?", "answer": "A.", "x": 1}]}),
        ("bullets", {"answers": []}),
        ("bullets", answers(2, answer="  ")),
    ],
)
async def test_role_interview_bodies_are_capped(
    example_master: Settings, path: str, body: object
) -> None:
    llm = FakeLLM()
    resp = await post_role(example_master, llm, path, body)
    assert resp.status_code == 422
    assert not llm.calls


@pytest.mark.parametrize(
    ("error", "code"),
    [
        (LLMNotConfigured("no key"), "llm_not_configured"),
        (LLMUnavailable("overloaded"), "llm_unavailable"),
        (LLMError("bad answer"), "llm_unavailable"),
    ],
)
async def test_role_interview_model_failures_are_503(
    example_master: Settings, error: LLMError, code: str
) -> None:
    resp = await post_role(example_master, FakeLLM({"RoleQuestions": [error]}), "questions", {})
    assert resp.status_code == 503
    assert resp.json()["code"] == code


async def test_role_bullets_are_not_returned_when_the_judge_fails(
    example_master: Settings,
) -> None:
    llm = FakeLLM()
    llm.add(RoleBullets, RoleBullets(bullets=[DASHBOARD]))
    llm.add(RewriteVerdicts, LLMUnavailable("timed out"))
    resp = await post_role(example_master, llm, "bullets", ROLE_ANSWERS)
    assert resp.status_code == 503
    assert resp.json()["code"] == "llm_unavailable"
    assert DASHBOARD not in resp.text


class SlowLLM:
    async def structured(self, **_: object) -> NoReturn:
        await asyncio.sleep(10)
        raise AssertionError("should have timed out")


async def test_a_slow_model_is_cut_off(
    example_master: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(resume_routes, "_LLM_DEADLINE", 0.05)
    resp = await post_role(example_master, SlowLLM(), "questions", {})
    assert resp.status_code == 503
    assert resp.json()["code"] == "llm_unavailable"


async def test_blank_answers_do_not_count_toward_the_cap(example_master: Settings) -> None:
    body = {"answers": [{"question": "Q?", "answer": ""}] * 25 + ROLE_ANSWERS["answers"]}
    llm = FakeLLM({"RoleQuestions": [RoleQuestions(questions=["Which tools?"])]})
    resp = await post_role(example_master, llm, "questions", body)
    assert resp.status_code == 200


@pytest.mark.parametrize("path", ["questions", "bullets"])
async def test_role_interview_caps_the_answer_text_in_all(
    example_master: Settings, path: str
) -> None:
    llm = FakeLLM()
    resp = await post_role(example_master, llm, path, answers(6, answer="a" * 1700))
    assert resp.status_code == 422
    assert not llm.calls


async def test_role_interview_counts_the_questions_too(example_master: Settings) -> None:
    llm = FakeLLM()
    body = answers(19, question="q" * 500, answer="a" * 40)
    resp = await post_role(example_master, llm, "questions", body)
    assert resp.status_code == 422
    assert not llm.calls


async def test_role_interview_bounds_even_blank_answers(example_master: Settings) -> None:
    llm = FakeLLM()
    resp = await post_role(example_master, llm, "questions", answers(101, answer=""))
    assert resp.status_code == 422
    assert not llm.calls
