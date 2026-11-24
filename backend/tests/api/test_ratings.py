import uuid
from datetime import UTC, datetime

import httpx
import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from teky.db.models import Job, JobRating
from teky.domain.enums import EntityType, RatingSource, RatingVerdict
from teky.services.events import record_event
from teky.services.ratings import save_rating
from tests.factories import make_job

pytestmark = pytest.mark.db


async def _next(client: httpx.AsyncClient, *skip: uuid.UUID) -> dict:
    resp = await client.get("/api/ratings/next", params={"skip": [str(s) for s in skip]})
    assert resp.status_code == 200
    body: dict = resp.json()
    return body


async def _rate(client: httpx.AsyncClient, job_id: uuid.UUID | str, verdict: str = "yes") -> None:
    resp = await client.put(f"/api/jobs/{job_id}/rating", json={"verdict": verdict})
    assert resp.status_code == 200


async def test_saving_a_rating_twice_keeps_the_latest(
    client: httpx.AsyncClient, db: AsyncSession
) -> None:
    job = await make_job(db, "Platform Engineer", fit_score=0.8)
    first = await client.put(f"/api/jobs/{job.id}/rating", json={"verdict": "yes", "reason": "a"})
    assert first.status_code == 200
    second = await client.put(f"/api/jobs/{job.id}/rating", json={"verdict": "no"})
    assert second.status_code == 200
    assert second.json()["reason"] is None

    rows = (await db.scalars(select(JobRating))).all()
    assert len(rows) == 1
    assert (rows[0].job_id, rows[0].verdict, rows[0].reason, rows[0].source) == (
        job.id,
        RatingVerdict.NO,
        None,
        RatingSource.MANUAL,
    )


async def test_rerating_moves_updated_at(client: httpx.AsyncClient, db: AsyncSession) -> None:
    job = await make_job(db, "Platform Engineer", fit_score=0.8)
    await _rate(client, job.id)
    old = datetime(2020, 1, 1, tzinfo=UTC)
    await db.execute(update(JobRating).values(updated_at=old))
    await _rate(client, job.id, "no")

    rating = await db.scalar(select(JobRating).execution_options(populate_existing=True))
    assert rating is not None
    assert rating.updated_at > old


async def test_an_automatic_rating_never_overwrites_a_manual_one(db: AsyncSession) -> None:
    job = await make_job(db, "Platform Engineer", fit_score=0.8)
    now = datetime.now(UTC)

    async def rate(verdict: RatingVerdict, source: RatingSource) -> JobRating:
        return await save_rating(db, job.id, verdict=verdict, reason=None, source=source, now=now)

    first = await rate(RatingVerdict.YES, RatingSource.APPLIED)
    assert (first.verdict, first.source) == (RatingVerdict.YES, RatingSource.APPLIED)
    dismissed = await rate(RatingVerdict.NO, RatingSource.DISMISSED)
    assert (dismissed.verdict, dismissed.source) == (RatingVerdict.YES, RatingSource.APPLIED)
    manual = await rate(RatingVerdict.MAYBE, RatingSource.MANUAL)
    assert (manual.verdict, manual.source) == (RatingVerdict.MAYBE, RatingSource.MANUAL)
    kept = await rate(RatingVerdict.YES, RatingSource.APPLIED)
    assert (kept.verdict, kept.source) == (RatingVerdict.MAYBE, RatingSource.MANUAL)
    again = await rate(RatingVerdict.NO, RatingSource.MANUAL)
    assert (again.verdict, again.source) == (RatingVerdict.NO, RatingSource.MANUAL)


async def test_a_blank_reason_is_saved_as_none(client: httpx.AsyncClient, db: AsyncSession) -> None:
    job = await make_job(db, "Platform Engineer", fit_score=0.8)
    resp = await client.put(f"/api/jobs/{job.id}/rating", json={"verdict": "maybe", "reason": "  "})
    assert resp.json()["reason"] is None


async def test_rating_an_unknown_job_is_404(client: httpx.AsyncClient) -> None:
    resp = await client.put(f"/api/jobs/{uuid.uuid4()}/rating", json={"verdict": "yes"})
    assert resp.status_code == 404


async def test_next_to_rate_alternates_score_bands(
    client: httpx.AsyncClient, db: AsyncSession
) -> None:
    high = await make_job(db, "High Fit", fit_score=0.9)
    middle = await make_job(db, "Middle Fit", fit_score=0.45)
    low = await make_job(db, "Low Fit", fit_score=0.1)

    seen = []
    for _ in range(3):
        body = await _next(client)
        seen.append((body["band"], body["job"]["id"]))
        await _rate(client, body["job"]["id"])
    assert seen == [("high", str(high.id)), ("middle", str(middle.id)), ("low", str(low.id))]
    last = await _next(client)
    assert (last["job"], last["band"], last["rated"]) == (None, None, 3)


async def test_next_to_rate_falls_through_an_empty_band(
    client: httpx.AsyncClient, db: AsyncSession
) -> None:
    middle = await make_job(db, "Middle Fit", fit_score=0.45)
    low = await make_job(db, "Low Fit", fit_score=0.1)

    first = await _next(client)
    assert (first["band"], first["job"]["id"]) == ("middle", str(middle.id))
    await _rate(client, middle.id)
    # One rating so far starts at the middle band again, which is now empty.
    second = await _next(client)
    assert (second["band"], second["job"]["id"]) == ("low", str(low.id))


async def test_next_to_rate_spreads_over_the_bands_left(
    client: httpx.AsyncClient, db: AsyncSession
) -> None:
    for n in range(2):
        await make_job(db, f"Middle {n}", fit_score=0.45)
        await make_job(db, f"Low {n}", fit_score=0.1)

    bands = []
    for _ in range(4):
        body = await _next(client)
        bands.append(body["band"])
        await _rate(client, body["job"]["id"])
    assert bands == ["middle", "low", "middle", "low"]


async def test_next_to_rate_leaves_out_rated_closed_unscored_provisional_and_rejected(
    client: httpx.AsyncClient, db: AsyncSession
) -> None:
    rated = await make_job(db, "Rated", fit_score=0.9)
    await make_job(db, "Closed", fit_score=0.9, closed=True)
    await make_job(db, "Unscored")
    provisional = await make_job(db, "Provisional", fit_score=0.9)
    provisional.fit_provisional = True
    rejected = await make_job(db, "Prefilter Rejected", fit_score=0.0)
    record_event(db, EntityType.JOB, rejected.id, "fit_scored", {"score": 0.0, "rejected": "title"})
    await db.flush()
    await _rate(client, rated.id)

    body = await _next(client)
    assert body["job"] is None


async def test_next_to_rate_offers_a_job_the_scorer_gave_zero(
    client: httpx.AsyncClient, db: AsyncSession
) -> None:
    job = await make_job(db, "Sales Lead", fit_score=0.0)
    record_event(db, EntityType.JOB, job.id, "fit_scored", {"score": 0.0, "reasons": ["Sales"]})
    await db.flush()

    body = await _next(client)
    assert (body["band"], body["job"]["id"]) == ("low", str(job.id))


async def test_next_to_rate_takes_a_long_skip_list(
    client: httpx.AsyncClient, db: AsyncSession
) -> None:
    job = await make_job(db, "Platform Engineer", fit_score=0.9)
    body = await _next(client, *(uuid.uuid4() for _ in range(80)))
    assert body["job"]["id"] == str(job.id)


async def test_next_to_rate_honours_skip(client: httpx.AsyncClient, db: AsyncSession) -> None:
    first = await make_job(db, "First", fit_score=0.9)
    second = await make_job(db, "Second", fit_score=0.8)
    assert (await _next(client))["job"]["id"] in {str(first.id), str(second.id)}
    body = await _next(client, first.id)
    assert body["job"]["id"] == str(second.id)
    assert (await _next(client, first.id, second.id))["job"] is None


async def test_next_to_rate_carries_the_score_reasons(
    client: httpx.AsyncClient, db: AsyncSession
) -> None:
    job = await make_job(db, "Platform Engineer", fit_score=0.9, description="x" * 700)
    record_event(
        db,
        EntityType.JOB,
        job.id,
        "fit_scored",
        {"score": 0.9, "reasons": ["Matches the stack"], "red_flags": ["On-site only"]},
    )
    await db.flush()

    body = await _next(client)
    assert body["job"]["reasons"] == ["Matches the stack"]
    assert body["job"]["red_flags"] == ["On-site only"]
    assert body["job"]["company_name"] == "Acme"
    assert body["job"]["description"] == "x" * 700
    assert body["target"] == 60

    bare = await make_job(db, "Other Role", fit_score=0.5)
    other = await _next(client, job.id)
    assert other["job"]["id"] == str(bare.id)
    assert (other["job"]["reasons"], other["job"]["red_flags"]) == ([], [])


async def test_next_to_rate_sends_the_whole_description(
    client: httpx.AsyncClient, db: AsyncSession
) -> None:
    text = "intro " * 50 + "the actual duties"
    job = await make_job(db, "Platform Engineer", fit_score=0.9, description=text)
    body = await _next(client)
    assert body["job"]["description"] == text
    assert body["job"]["description"].endswith("the actual duties")
    assert "description_excerpt" not in body["job"]

    blank = await make_job(db, "Blank Role", fit_score=0.8, description="   \n")
    other = await _next(client, job.id)
    assert other["job"]["id"] == str(blank.id)
    assert other["job"]["description"] is None


async def test_next_to_rate_stops_at_the_seed_size(
    client: httpx.AsyncClient, db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("teky.services.ratings.SEED_SIZE", 2)
    jobs: list[Job] = [await make_job(db, f"Role {n}", fit_score=0.9) for n in range(3)]
    body = await _next(client)
    assert body["target"] == 2
    await _rate(client, jobs[0].id)
    await _rate(client, jobs[1].id)
    done = await _next(client)
    assert (done["job"], done["rated"]) == (None, 2)


async def test_a_rating_the_prefilter_later_rejects_stops_counting(
    client: httpx.AsyncClient, db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("teky.services.ratings.SEED_SIZE", 2)
    jobs: list[Job] = [await make_job(db, f"Role {n}", fit_score=0.9) for n in range(3)]
    await _rate(client, jobs[0].id, "no")
    await _rate(client, jobs[1].id)
    # A new exclusion rule re-prefilters a rated job to 0.0: the eval no longer reads it.
    await db.execute(update(Job).where(Job.id == jobs[0].id).values(fit_score=0.0))
    record_event(db, EntityType.JOB, jobs[0].id, "fit_scored", {"score": 0.0, "rejected": "title"})
    await db.flush()

    body = await _next(client)
    assert body["rated"] == 1
    assert body["job"]["id"] == str(jobs[2].id)
