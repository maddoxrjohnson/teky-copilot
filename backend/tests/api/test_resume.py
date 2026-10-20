import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from teky.config import REPO_ROOT, Settings
from teky.db.models import Job, ResumeVersion
from teky.resume.models import MasterResume, TailoredSnapshot, load_master
from tests.clients import client_with
from tests.factories import make_application, make_job
from tests.resume.samples import blank_pdf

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
