import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from teky.db.models import JobSourceRecord
from teky.domain.enums import JobSource
from teky.services.jobs import upsert_company, upsert_job_from_source
from tests.factories import make_job, posting

pytestmark = pytest.mark.db


async def test_companies_list(client: httpx.AsyncClient, db: AsyncSession) -> None:
    company = await upsert_company(db, "Initech")
    resp = await client.get("/api/companies")
    assert resp.status_code == 200
    body = resp.json()
    assert body["total"] == 1
    assert body["items"][0]["id"] == str(company.id)


async def test_jobs_sorted_by_fit_then_recency(client: httpx.AsyncClient, db: AsyncSession) -> None:
    now = datetime.now(UTC)
    unscored = await make_job(db, "Unscored", posted_at=now)
    older = await make_job(db, "Older", fit_score=0.8, posted_at=now - timedelta(days=3))
    newer = await make_job(db, "Newer", fit_score=0.8, posted_at=now)
    best = await make_job(db, "Best", fit_score=0.95)

    resp = await client.get("/api/jobs")
    assert resp.status_code == 200
    ids = [item["id"] for item in resp.json()["items"]]
    assert ids == [str(j.id) for j in (best, newer, older, unscored)]


async def test_jobs_filters(client: httpx.AsyncClient, db: AsyncSession) -> None:
    platform = await make_job(db, "Platform Engineer", company="Globex", fit_score=0.9)
    await make_job(db, "Data Analyst", company="Globex", fit_score=0.4)
    await make_job(db, "Platform Lead", fit_score=0.7, closed=True)

    async def titles(**params: str | float) -> list[str]:
        resp = await client.get("/api/jobs", params=params)
        assert resp.status_code == 200
        return sorted(item["title"] for item in resp.json()["items"])

    assert await titles(q="platform") == ["Platform Engineer", "Platform Lead"]
    assert await titles(status="open", q="platform") == ["Platform Engineer"]
    assert await titles(status="closed") == ["Platform Lead"]
    assert await titles(min_fit_score=0.5) == ["Platform Engineer", "Platform Lead"]
    assert await titles(company_id=str(platform.company_id)) == [
        "Data Analyst",
        "Platform Engineer",
    ]
    assert await titles(q="100%") == []


async def test_jobs_pagination(client: httpx.AsyncClient, db: AsyncSession) -> None:
    for score in (0.9, 0.8, 0.7):
        await make_job(db, f"Job {score}", fit_score=score)

    resp = await client.get("/api/jobs", params={"limit": 2, "offset": 1})
    body = resp.json()
    assert body["total"] == 3
    assert (body["limit"], body["offset"]) == (2, 1)
    assert [item["title"] for item in body["items"]] == ["Job 0.8", "Job 0.7"]


async def test_jobs_rejects_bad_limit(client: httpx.AsyncClient) -> None:
    resp = await client.get("/api/jobs", params={"limit": 0})
    assert resp.status_code == 422
    assert resp.json()["code"] == "validation_error"


async def test_job_detail_includes_company_and_sources(
    client: httpx.AsyncClient, db: AsyncSession
) -> None:
    job = await make_job(db)
    resp = await client.get(f"/api/jobs/{job.id}")
    assert resp.status_code == 200
    body = resp.json()
    assert body["company"]["name"] == "Acme"
    assert [s["source"] for s in body["sources"]] == ["greenhouse"]


async def test_job_sources_list_most_recently_seen_first(
    client: httpx.AsyncClient, db: AsyncSession
) -> None:
    now = datetime.now(UTC)
    sources = (JobSource.LINKEDIN, JobSource.GREENHOUSE, JobSource.INDEED)
    for age, source in zip((1, 2, 0), sources, strict=True):
        job = await upsert_job_from_source(db, posting(source=source))
        await db.execute(
            update(JobSourceRecord)
            .where(JobSourceRecord.source == source)
            .values(seen_at=now - timedelta(hours=age))
        )

    body = (await client.get(f"/api/jobs/{job.id}")).json()
    assert [s["source"] for s in body["sources"]] == ["indeed", "linkedin", "greenhouse"]


async def test_job_detail_not_found(client: httpx.AsyncClient) -> None:
    resp = await client.get(f"/api/jobs/{uuid.uuid4()}")
    assert resp.status_code == 404
    assert resp.json()["code"] == "not_found"


async def test_jobs_list_platforms_it_was_seen_on(
    client: httpx.AsyncClient, db: AsyncSession
) -> None:
    for source in (JobSource.LINKEDIN, JobSource.HIRINGCAFE, JobSource.LINKEDIN):
        await upsert_job_from_source(db, posting(source=source))

    [item] = (await client.get("/api/jobs")).json()["items"]
    assert sorted(item["platforms"]) == ["hiringcafe", "linkedin"]
