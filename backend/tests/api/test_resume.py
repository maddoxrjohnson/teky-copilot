import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest
from asgi_lifespan import LifespanManager
from sqlalchemy.ext.asyncio import AsyncSession

from teky.api.app import create_app
from teky.config import REPO_ROOT, Settings
from teky.db.models import ResumeVersion
from teky.resume.models import MasterResume, load_master
from tests.factories import make_job
from tests.fakes import FakeQueue
from tests.resume.samples import blank_pdf

EXAMPLE = REPO_ROOT / "resume/example.yaml"


async def make_version(db: AsyncSession, pdf_path: Path | None = None) -> ResumeVersion:
    job = await make_job(db)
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
    assert "tex_source" not in body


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


@asynccontextmanager
async def client_with(settings: Settings) -> AsyncIterator[httpx.AsyncClient]:
    app = create_app(settings, queue=FakeQueue())
    async with (
        LifespanManager(app) as manager,
        httpx.AsyncClient(transport=httpx.ASGITransport(app=manager.app), base_url="http://t") as c,
    ):
        yield c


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
