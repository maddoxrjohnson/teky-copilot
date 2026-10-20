import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from teky.db.models import Application, ReviewItem
from teky.domain.applications import ApplicationStatus
from teky.domain.outreach import OutreachStatus
from teky.services.workflow import transition_application, transition_outreach
from tests.factories import make_application, make_draft

pytestmark = pytest.mark.db


async def _pending_application(db: AsyncSession) -> Application:
    app = await make_application(db, resume=True)
    for status in (
        ApplicationStatus.MATCHED,
        ApplicationStatus.TAILORED,
        ApplicationStatus.PENDING_REVIEW,
    ):
        await transition_application(db, app, status)
    return app


async def _only_pending_item(client: httpx.AsyncClient) -> str:
    resp = await client.get("/api/review-items")
    assert resp.status_code == 200
    items = resp.json()["items"]
    assert len(items) == 1
    item_id: str = items[0]["id"]
    return item_id


async def test_approve_moves_application_to_approved(
    client: httpx.AsyncClient,
    db: AsyncSession,
) -> None:
    app = await _pending_application(db)
    item_id = await _only_pending_item(client)

    resp = await client.post(f"/api/review-items/{item_id}/approve", json={"notes": "looks good"})
    assert resp.status_code == 200
    assert resp.json()["status"] == "approved"
    assert resp.json()["notes"] == "looks good"

    fetched = await client.get(f"/api/applications/{app.id}")
    assert fetched.json()["status"] == "approved"
    assert (await client.get("/api/review-items")).json()["total"] == 0
    approved = await client.get("/api/review-items", params={"status": "approved"})
    assert approved.json()["total"] == 1


async def test_reject_without_body(
    client: httpx.AsyncClient,
    db: AsyncSession,
) -> None:
    app = await _pending_application(db)
    item_id = await _only_pending_item(client)

    resp = await client.post(f"/api/review-items/{item_id}/reject")
    assert resp.status_code == 200
    assert (await client.get(f"/api/applications/{app.id}")).json()["status"] == "rejected"


async def test_resolving_twice_conflicts(
    client: httpx.AsyncClient,
    db: AsyncSession,
) -> None:
    await _pending_application(db)
    item_id = await _only_pending_item(client)

    assert (await client.post(f"/api/review-items/{item_id}/approve")).status_code == 200
    again = await client.post(f"/api/review-items/{item_id}/reject")
    assert again.status_code == 409
    assert again.json()["code"] == "already_resolved"


async def test_invalid_transition_maps_to_409(
    client: httpx.AsyncClient,
    db: AsyncSession,
) -> None:
    app = await _pending_application(db)
    item_id = await _only_pending_item(client)
    # Force the subject out of band so the approval's own transition is illegal.
    await db.execute(
        update(Application)
        .where(Application.id == app.id)
        .values(status=ApplicationStatus.WITHDRAWN)
    )

    resp = await client.post(f"/api/review-items/{item_id}/approve")
    assert resp.status_code == 409
    assert resp.json()["code"] == "invalid_transition"
    pending = await client.get("/api/review-items")
    assert pending.json()["items"][0]["id"] == item_id
    status = await db.scalar(select(Application.status).where(Application.id == app.id))
    assert status is ApplicationStatus.WITHDRAWN


async def test_approving_a_needs_human_item(client: httpx.AsyncClient, db: AsyncSession) -> None:
    app = await make_application(db, status=ApplicationStatus.SUBMITTING)
    await transition_application(db, app, ApplicationStatus.NEEDS_HUMAN, reason="captcha")
    item_id = await _only_pending_item(client)

    resp = await client.post(f"/api/review-items/{item_id}/approve")
    assert resp.status_code == 200
    assert resp.json()["kind"] == "needs_human"
    fetched = (await client.get(f"/api/applications/{app.id}")).json()
    assert (fetched["status"], fetched["failure_reason"]) == ("approved", None)


async def test_review_queue_lists_oldest_first(client: httpx.AsyncClient, db: AsyncSession) -> None:
    now = datetime.now(UTC)
    apps = [await _pending_application(db) for _ in range(3)]
    for age, app in zip((1, 3, 2), apps, strict=True):
        await db.execute(
            update(ReviewItem)
            .where(ReviewItem.subject_id == app.id)
            .values(created_at=now - timedelta(hours=age))
        )

    items = (await client.get("/api/review-items")).json()["items"]
    assert [i["subject_id"] for i in items] == [str(apps[i].id) for i in (1, 2, 0)]


async def test_review_item_not_found(client: httpx.AsyncClient) -> None:
    resp = await client.post(f"/api/review-items/{uuid.uuid4()}/approve")
    assert resp.status_code == 404
    assert resp.json()["code"] == "not_found"


async def test_outreach_list_and_approval(client: httpx.AsyncClient, db: AsyncSession) -> None:
    await make_draft(db)
    pending = await make_draft(db)
    await transition_outreach(db, pending, OutreachStatus.PENDING_REVIEW)

    assert (await client.get("/api/outreach-drafts")).json()["total"] == 2
    filtered = await client.get("/api/outreach-drafts", params={"status": "pending_review"})
    assert [d["id"] for d in filtered.json()["items"]] == [str(pending.id)]

    item_id = await _only_pending_item(client)
    assert (await client.post(f"/api/review-items/{item_id}/approve")).status_code == 200
    approved = await client.get("/api/outreach-drafts", params={"status": "approved"})
    assert [d["id"] for d in approved.json()["items"]] == [str(pending.id)]


async def test_events_for_entity(
    client: httpx.AsyncClient,
    db: AsyncSession,
) -> None:
    app = await _pending_application(db)

    resp = await client.get("/api/events", params={"entity_id": str(app.id)})
    assert resp.status_code == 200
    moves = [(e["payload"]["from"], e["payload"]["to"]) for e in resp.json()["items"]]
    assert moves == [
        ("discovered", "matched"),
        ("matched", "tailored"),
        ("tailored", "pending_review"),
    ]


async def test_events_filter_by_entity_type(client: httpx.AsyncClient, db: AsyncSession) -> None:
    await _pending_application(db)

    async def kinds(entity_type: str) -> set[str]:
        resp = await client.get("/api/events", params={"entity_type": entity_type})
        assert resp.status_code == 200
        return {e["entity_type"] for e in resp.json()["items"]}

    assert await kinds("review_item") == {"review_item"}
    assert await kinds("application") == {"application"}
    assert (await client.get("/api/events", params={"entity_type": "bogus"})).status_code == 422


async def test_an_application_without_a_resume_cant_be_approved(
    client: httpx.AsyncClient, db: AsyncSession
) -> None:
    app = await make_application(db, status=ApplicationStatus.MATCHED)
    await transition_application(db, app, ApplicationStatus.NEEDS_HUMAN, reason="no description")
    item_id = await _only_pending_item(client)

    resp = await client.post(f"/api/review-items/{item_id}/approve")

    assert resp.status_code == 409
    assert resp.json()["code"] == "missing_resume"
    fetched = await client.get(f"/api/applications/{app.id}")
    assert fetched.json()["status"] == "needs_human"
    assert (await client.get("/api/review-items")).json()["total"] == 1
