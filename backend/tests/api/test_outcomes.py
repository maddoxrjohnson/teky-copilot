import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from teky.domain.applications import ApplicationStatus
from tests.factories import events_for, make_application

pytestmark = pytest.mark.db


async def test_record_and_clear_an_outcome(client: httpx.AsyncClient, db: AsyncSession) -> None:
    app = await make_application(db, status=ApplicationStatus.SUBMITTED)
    url = f"/api/applications/{app.id}/outcome"

    resp = await client.patch(url, json={"outcome": "interview", "note": "phone screen Tuesday"})
    assert resp.status_code == 200
    assert resp.json()["outcome"] == "interview"
    assert resp.json()["outcome_at"] is not None

    cleared = (await client.patch(url, json={"outcome": "none"})).json()
    assert (cleared["outcome"], cleared["outcome_at"]) == ("none", None)

    recorded = [e.payload for e in await events_for(db, app.id) if e.kind == "outcome_recorded"]
    assert recorded == [
        {"from": "none", "to": "interview", "note": "phone screen Tuesday", "actor": "human"},
        {"from": "interview", "to": "none", "note": None, "actor": "human"},
    ]


async def test_same_outcome_twice_records_one_event(
    client: httpx.AsyncClient, db: AsyncSession
) -> None:
    app = await make_application(db, status=ApplicationStatus.SUBMITTED)
    for _ in range(2):
        resp = await client.patch(f"/api/applications/{app.id}/outcome", json={"outcome": "offer"})
        assert resp.status_code == 200
    kinds = [e.kind for e in await events_for(db, app.id)]
    assert kinds.count("outcome_recorded") == 1


async def test_outcome_needs_a_submitted_application(
    client: httpx.AsyncClient, db: AsyncSession
) -> None:
    app = await make_application(db, status=ApplicationStatus.PENDING_REVIEW)
    resp = await client.patch(f"/api/applications/{app.id}/outcome", json={"outcome": "rejected"})
    assert resp.status_code == 409
    assert resp.json()["code"] == "not_submitted"


async def test_outcome_rejects_unknown_values(client: httpx.AsyncClient, db: AsyncSession) -> None:
    app = await make_application(db, status=ApplicationStatus.SUBMITTED)
    resp = await client.patch(f"/api/applications/{app.id}/outcome", json={"outcome": "ghosted"})
    assert resp.status_code == 422


async def test_an_interview_stage_is_recorded_by_hand(
    client: httpx.AsyncClient, db: AsyncSession
) -> None:
    app = await make_application(db, status=ApplicationStatus.SUBMITTED)

    resp = await client.post(
        f"/api/applications/{app.id}/interviews", json={"kind": "online_assessment"}
    )

    assert resp.status_code == 200
    assert resp.json()["outcome"] == "interview"
    [stage] = [e.payload for e in await events_for(db, app.id) if e.kind == "interview"]
    assert (stage["kind"], stage["actor"]) == ("online_assessment", "human")
    pending = await make_application(db, status=ApplicationStatus.PENDING_REVIEW)
    resp = await client.post(f"/api/applications/{pending.id}/interviews", json={"kind": "other"})
    assert resp.status_code == 409
