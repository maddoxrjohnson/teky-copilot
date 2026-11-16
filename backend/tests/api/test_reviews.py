import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import event, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from teky.db.models import Application, Contact, Job, ReviewItem
from teky.domain.applications import ApplicationStatus
from teky.domain.enums import OutreachChannel
from teky.domain.outreach import OutreachStatus
from teky.services.workflow import transition_application, transition_outreach
from tests.factories import events_for, make_application, make_draft
from tests.fakes import FakeQueue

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
    assert fetched.json()["submit_live"] is False
    assert (await client.get("/api/review-items")).json()["total"] == 0
    approved = await client.get("/api/review-items", params={"status": "approved"})
    assert approved.json()["total"] == 1


async def test_one_approval_can_submit_for_real(
    client: httpx.AsyncClient, db: AsyncSession, queue: FakeQueue
) -> None:
    app = await _pending_application(db)
    item_id = await _only_pending_item(client)

    resp = await client.post(f"/api/review-items/{item_id}/approve", json={"submit_for_real": True})
    assert resp.status_code == 200
    assert (await client.get(f"/api/applications/{app.id}")).json()["submit_live"] is True
    assert "submit_for_real" in [e.kind for e in await events_for(db, app.id)]
    assert queue.jobs


async def test_a_practice_application_cannot_be_approved(
    client: httpx.AsyncClient, db: AsyncSession, queue: FakeQueue
) -> None:
    app = await _pending_application(db)
    app.practice = True
    await db.flush()
    [item_id] = await db.scalars(select(ReviewItem.id).where(ReviewItem.subject_id == app.id))

    resp = await client.post(f"/api/review-items/{item_id}/approve", json={"submit_for_real": True})

    assert resp.status_code == 409
    assert resp.json()["code"] == "practice_application"
    fetched = (await client.get(f"/api/applications/{app.id}")).json()
    assert (fetched["status"], fetched["submit_live"]) == ("pending_review", False)
    assert not queue.jobs
    # Made real, it goes through review like any other.
    await client.post(f"/api/applications/{app.id}/make-real")
    resp = await client.post(f"/api/review-items/{item_id}/approve")
    assert resp.status_code == 200


async def test_practice_applications_stay_out_of_the_review_queue(
    client: httpx.AsyncClient, db: AsyncSession
) -> None:
    app = await _pending_application(db)
    app.practice = True
    await db.flush()

    assert (await client.get("/api/review-items")).json()["total"] == 0
    # The application's own page still finds its review.
    own = await client.get("/api/review-items", params={"subject_id": str(app.id)})
    assert own.json()["total"] == 1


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
    # An email would need Gmail to schedule it; a LinkedIn draft just waits for the extension.
    pending.channel = OutreachChannel.LINKEDIN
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


async def test_events_filter_by_kind_newest_first(
    client: httpx.AsyncClient, db: AsyncSession
) -> None:
    app = await _pending_application(db)

    resp = await client.get(
        "/api/events",
        params={
            "entity_id": str(app.id),
            "kind": "status_changed",
            "newest_first": True,
            "limit": 1,
        },
    )

    page = resp.json()
    assert page["total"] == 3
    [latest] = page["items"]
    assert latest["payload"]["to"] == "pending_review"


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


async def test_review_items_embed_their_subjects(
    client: httpx.AsyncClient, db: AsyncSession
) -> None:
    app = await _pending_application(db)
    job = await db.get_one(Job, app.job_id)
    job.fit_score = 0.87
    draft = await make_draft(db)
    draft.subject = "Hello"
    await transition_outreach(db, draft, OutreachStatus.PENDING_REVIEW)

    items = {i["subject_id"]: i for i in (await client.get("/api/review-items")).json()["items"]}

    assert items[str(app.id)]["subject"] == {
        "type": "application",
        "application_id": str(app.id),
        "job_id": str(job.id),
        "job_title": "Backend Engineer",
        "company_name": "Acme",
        "channel": "ats",
        "fit_score": 0.87,
        "status": "pending_review",
        "resume_version_id": str(app.resume_version_id),
        "form": None,
    }
    assert items[str(draft.id)]["subject"] == {
        "type": "outreach",
        "draft_id": str(draft.id),
        "contact_id": str(draft.contact_id),
        "contact_name": "Ada",
        "company_name": "Acme",
        "channel": "email",
        "subject": "Hello",
        "to_email": None,
        "status": "pending_review",
        "approval_blocker": "Can't send yet: the draft to Ada has no address. Open it to fix that.",
    }


@contextmanager
def counting_queries(db: AsyncSession) -> Iterator[list[str]]:
    statements: list[str] = []

    def count(*args: Any) -> None:
        statements.append(args[2])

    engine = db.bind.engine.sync_engine
    event.listen(engine, "before_cursor_execute", count)
    try:
        yield statements
    finally:
        event.remove(engine, "before_cursor_execute", count)


async def test_review_subjects_load_in_a_query_per_kind(
    client: httpx.AsyncClient, db: AsyncSession
) -> None:
    async def queries_for_page() -> int:
        with counting_queries(db) as statements:
            assert (await client.get("/api/review-items")).status_code == 200
        return len(statements)

    await _pending_application(db)
    draft = await make_draft(db)
    await transition_outreach(db, draft, OutreachStatus.PENDING_REVIEW)
    few = await queries_for_page()
    assert few > 0
    for _ in range(3):
        await _pending_application(db)
        draft = await make_draft(db)
        await transition_outreach(db, draft, OutreachStatus.PENDING_REVIEW)

    assert await queries_for_page() == few


async def test_review_items_filter_by_kind_and_subject(
    client: httpx.AsyncClient, db: AsyncSession
) -> None:
    app = await _pending_application(db)
    other = await _pending_application(db)
    draft = await make_draft(db)
    await transition_outreach(db, draft, OutreachStatus.PENDING_REVIEW)

    async def subjects(**params: str) -> list[str]:
        resp = await client.get("/api/review-items", params=params)
        assert resp.status_code == 200
        return sorted(i["subject_id"] for i in resp.json()["items"])

    assert await subjects(kind="outreach") == [str(draft.id)]
    assert await subjects(kind="application") == sorted([str(app.id), str(other.id)])
    assert await subjects(subject_id=str(other.id)) == [str(other.id)]
    assert await subjects(subject_id=str(other.id), kind="outreach") == []
    assert await subjects(subject_id=str(app.id), status="approved") == []
    assert (await client.get("/api/review-items", params={"kind": "bogus"})).status_code == 422


async def test_get_review_item(client: httpx.AsyncClient, db: AsyncSession) -> None:
    app = await _pending_application(db)
    item_id = await _only_pending_item(client)

    resp = await client.get(f"/api/review-items/{item_id}")
    assert resp.status_code == 200
    body = resp.json()
    assert (body["id"], body["kind"], body["status"]) == (item_id, "application", "pending")
    assert body["subject"]["application_id"] == str(app.id)

    decided = await client.post(f"/api/review-items/{item_id}/approve")
    assert decided.json()["subject"]["status"] == "approved"
    assert (await client.get(f"/api/review-items/{item_id}")).json()["status"] == "approved"


async def test_get_review_item_not_found(client: httpx.AsyncClient) -> None:
    resp = await client.get(f"/api/review-items/{uuid.uuid4()}")
    assert resp.status_code == 404
    assert resp.json()["code"] == "not_found"


async def test_outreach_drafts_embed_their_recipient(
    client: httpx.AsyncClient, db: AsyncSession
) -> None:
    draft = await make_draft(db)
    contact = await db.get_one(Contact, draft.contact_id)
    contact.title = "Recruiter"
    contact.email = "ada@example.com"
    await db.flush()
    recipient = {
        "contact_id": str(contact.id),
        "full_name": "Ada",
        "title": "Recruiter",
        "email": "ada@example.com",
        "email_status": "unverified",
        "linkedin_url": None,
        "company_name": "Acme",
    }

    [listed] = (await client.get("/api/outreach-drafts")).json()["items"]
    assert listed["recipient"] == recipient
    resp = await client.get(f"/api/outreach-drafts/{draft.id}")
    assert resp.status_code == 200
    assert resp.json() == listed


async def test_outreach_draft_not_found(client: httpx.AsyncClient) -> None:
    resp = await client.get(f"/api/outreach-drafts/{uuid.uuid4()}")
    assert resp.status_code == 404
    assert resp.json()["code"] == "not_found"
