import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from teky.db.models import Job, JobSourceRecord
from teky.domain.applications import ApplicationOutcome, ApplicationStatus
from teky.domain.enums import AtsProvider, JobSource
from teky.services.jobs import upsert_company, upsert_job_from_source
from tests.factories import DESCRIPTION, make_application, make_job, posting
from tests.fakes import FakeQueue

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


async def test_job_detail_lists_earlier_applications_to_the_role(
    client: httpx.AsyncClient, db: AsyncSession
) -> None:
    old = await make_job(db, closed=True)
    job = await make_job(db, description=DESCRIPTION)
    job.role_key = old.role_key
    first = await make_application(db, old, ApplicationStatus.SUBMITTED)
    first.submitted_at = datetime.now(UTC) - timedelta(days=60)
    first.outcome = ApplicationOutcome.REJECTED
    first.created_at = datetime.now(UTC) - timedelta(days=61)
    await db.flush()
    other = await make_job(db, "Frontend Engineer")
    await make_application(db, other, ApplicationStatus.SUBMITTED)
    second = await make_application(db, job, ApplicationStatus.PENDING_REVIEW)

    body = (await client.get(f"/api/jobs/{job.id}")).json()

    assert [a["id"] for a in body["previous_applications"]] == [str(second.id), str(first.id)]
    assert body["previous_applications"][1] == {
        "id": str(first.id),
        "job_id": str(old.id),
        "status": "submitted",
        "channel": "ats",
        "outcome": "rejected",
        "submitted_at": first.submitted_at.isoformat().replace("+00:00", "Z"),
        "applied_at": None,
        "created_at": first.created_at.isoformat().replace("+00:00", "Z"),
    }
    fresh = (await client.get(f"/api/jobs/{other.id}")).json()
    assert len(fresh["previous_applications"]) == 1


async def test_job_detail_leaves_practice_runs_out(
    client: httpx.AsyncClient, db: AsyncSession
) -> None:
    job = await make_job(db, description=DESCRIPTION)
    await make_application(db, job, ApplicationStatus.NEEDS_HUMAN, practice=True)

    body = (await client.get(f"/api/jobs/{job.id}")).json()

    assert body["previous_applications"] == []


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


async def waiting_job(
    db: AsyncSession, title: str = "Platform Engineer", score: float = 0.8
) -> Job:
    """Scored from an alert alone, so it waits for a description."""
    job = await make_job(db, title, fit_score=score)
    job.fit_provisional = True
    await db.flush()
    return job


async def test_jobs_waiting_for_a_description_are_listed_by_provisional_score(
    client: httpx.AsyncClient, db: AsyncSession
) -> None:
    low = await waiting_job(db, "Low", 0.5)
    high = await waiting_job(db, "High", 0.9)
    await make_job(db, "Described", fit_score=0.95, description=DESCRIPTION)
    applied = await waiting_job(db, "Applied", 0.99)
    await make_application(db, applied)

    body = (await client.get("/api/jobs", params={"needs_description": "true"})).json()

    assert [item["id"] for item in body["items"]] == [str(high.id), str(low.id)]
    first = body["items"][0]
    assert (first["fit_provisional"], first["has_description"]) == (True, False)
    assert first["description_source"] is None
    others = (await client.get("/api/jobs", params={"needs_description": "false"})).json()
    assert {item["title"] for item in others["items"]} == {"Described", "Applied"}


async def test_list_jobs_described_only_needs_a_real_description(
    client: httpx.AsyncClient, db: AsyncSession
) -> None:
    await waiting_job(db, "Provisional", 0.9)
    provisional_described = await make_job(
        db, "ProvisionalDescribed", fit_score=0.9, description=DESCRIPTION
    )
    provisional_described.fit_provisional = True
    await db.flush()
    await make_job(db, "Described", fit_score=0.9, description=DESCRIPTION)
    await make_job(db, "Unscored")
    await make_job(db, "Rejected", fit_score=0.0)
    await make_job(db, "UnscoredDescribed", description=DESCRIPTION)

    everything = (await client.get("/api/jobs")).json()
    described = (await client.get("/api/jobs", params={"described_only": "true"})).json()

    assert {item["title"] for item in everything["items"]} == {
        "Provisional",
        "ProvisionalDescribed",
        "Described",
        "Unscored",
        "Rejected",
        "UnscoredDescribed",
    }
    assert {item["title"] for item in described["items"]} == {"Described", "UnscoredDescribed"}


async def test_a_pasted_description_is_stored_and_queues_a_rescore(
    client: httpx.AsyncClient, db: AsyncSession, queue: FakeQueue
) -> None:
    job = await waiting_job(db)

    resp = await client.put(
        f"/api/jobs/{job.id}/description", json={"text": f"  {DESCRIPTION}\n\n\n"}
    )

    assert resp.status_code == 200
    body = resp.json()
    assert (body["description"], body["description_source"]) == (DESCRIPTION, "pasted")
    assert (body["has_description"], body["fit_provisional"]) == (True, True)
    assert queue.jobs == {f"rescore:{job.id}": ("rescore_job", (str(job.id),))}
    events = (await client.get("/api/events", params={"entity_id": str(job.id)})).json()
    assert "description_added" in [e["kind"] for e in events["items"]]
    listed = (await client.get("/api/jobs", params={"needs_description": "true"})).json()
    assert listed["total"] == 0


@pytest.mark.parametrize(
    ("text", "code"),
    [
        ("Apply now!", "validation_error"),
        ("x" * 30_001, "validation_error"),
        (" " * 250, "description_too_short"),
    ],
)
async def test_a_description_has_to_be_a_real_one(
    client: httpx.AsyncClient, db: AsyncSession, queue: FakeQueue, text: str, code: str
) -> None:
    job = await waiting_job(db)
    resp = await client.put(f"/api/jobs/{job.id}/description", json={"text": text})
    assert resp.status_code == 422
    assert resp.json()["code"] == code
    assert queue.jobs == {}


async def test_a_job_already_applied_to_keeps_its_description(
    client: httpx.AsyncClient, db: AsyncSession
) -> None:
    job = await waiting_job(db)
    await make_application(db, job)
    closed = await make_job(db, "Closed", closed=True)

    for target in (job, closed):
        resp = await client.put(f"/api/jobs/{target.id}/description", json={"text": DESCRIPTION})
        assert resp.status_code == 409
        assert resp.json()["code"] == "description_refused"
    missing = await client.put(f"/api/jobs/{uuid.uuid4()}/description", json={"text": DESCRIPTION})
    assert missing.status_code == 404


async def test_recheck_sends_waiting_jobs_back_through_ats_discovery(
    client: httpx.AsyncClient, db: AsyncSession, queue: FakeQueue
) -> None:
    checked = datetime.now(UTC) - timedelta(hours=1)
    waiting = await waiting_job(db, "Platform Engineer")
    unknown = await upsert_company(db, "Acme")
    unknown.ats_checked_at = checked
    known = await make_job(db, "Data Engineer", company="Globex", fit_score=0.7)
    known.fit_provisional = True
    globex = await upsert_company(db, "Globex")
    globex.ats_provider, globex.ats_slug = AtsProvider.GREENHOUSE, "globex"
    globex.ats_checked_at = checked
    described = await make_job(db, "Described", fit_score=0.95, description=DESCRIPTION)
    await db.flush()

    resp = await client.post("/api/jobs/recheck")

    assert resp.status_code == 202
    assert resp.json() == {"jobs": 2, "companies": 1, "queued": True}
    assert list(queue.jobs) == ["ingest_now"]
    for job in (waiting, known, described):
        await db.refresh(job)
    await db.refresh(unknown)
    await db.refresh(globex)
    assert (waiting.fit_score, known.fit_score, described.fit_score) == (None, None, 0.95)
    assert unknown.ats_checked_at is None
    # A known board is read again on every pass; its check date stays.
    assert globex.ats_checked_at == checked


async def test_recheck_with_nothing_waiting_queues_nothing(
    client: httpx.AsyncClient, queue: FakeQueue
) -> None:
    resp = await client.post("/api/jobs/recheck")
    assert resp.json() == {"jobs": 0, "companies": 0, "queued": False}
    assert queue.jobs == {}


async def test_rescore_scores_open_jobs_not_applied_to_again(
    client: httpx.AsyncClient, db: AsyncSession, queue: FakeQueue
) -> None:
    scored = await make_job(db, "Platform Engineer", fit_score=0.4, description=DESCRIPTION)
    waiting = await waiting_job(db, "Data Engineer")
    applied = await make_job(db, "Backend Engineer", fit_score=0.9, description=DESCRIPTION)
    await make_application(db, applied)
    closed = await make_job(db, "SRE", fit_score=0.7, closed=True)

    resp = await client.post("/api/jobs/rescore")

    assert resp.status_code == 202
    assert resp.json() == {"jobs": 2, "queued": True}
    assert list(queue.jobs) == ["ingest_now"]
    for job in (scored, waiting, applied, closed):
        await db.refresh(job)
    assert (scored.fit_score, waiting.fit_score) == (None, None)
    assert (applied.fit_score, closed.fit_score) == (0.9, 0.7)
