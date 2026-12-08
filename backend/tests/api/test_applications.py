import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from teky.db.models import Application, Job
from teky.domain.applications import ApplicationStatus
from teky.domain.enums import ApplicationChannel
from teky.services.workflow import transition_application
from tests.factories import DESCRIPTION, events_for, make_application, make_job
from tests.fakes import FakeQueue

pytestmark = pytest.mark.db


async def test_create_application(
    client: httpx.AsyncClient, db: AsyncSession, queue: FakeQueue
) -> None:
    job = await make_job(db, description=DESCRIPTION, fit_score=0.31)
    job.ats_job_id = "4012345"
    await db.flush()
    resp = await client.post("/api/applications", json={"job_id": str(job.id)})
    assert resp.status_code == 201
    body = resp.json()
    # Matched straight away, whatever the fit score: the user asked for it.
    assert body["status"] == "matched"
    assert body["channel"] == "ats"
    assert queue.jobs == {f"tailor:{body['id']}": ("tailor", (body["id"],))}

    fetched = await client.get(f"/api/applications/{body['id']}")
    assert fetched.json() == body

    events = (await client.get("/api/events", params={"entity_id": body["id"]})).json()["items"]
    assert sorted((e["kind"], e["payload"]) for e in events) == [
        ("created", {"job_id": str(job.id)}),
        (
            "status_changed",
            {
                "from": "discovered",
                "to": "matched",
                "reason": "created from the dashboard, fit score 0.31",
                "actor": "human",
            },
        ),
    ]


async def test_a_job_with_no_fit_score_yet_can_be_applied_to(
    client: httpx.AsyncClient, db: AsyncSession
) -> None:
    job = await make_job(db, description=DESCRIPTION, fit_score=None)
    resp = await client.post("/api/applications", json={"job_id": str(job.id)})
    assert resp.status_code == 201
    assert resp.json()["status"] == "matched"
    events = await events_for(db, uuid.UUID(resp.json()["id"]))
    moved = [e.payload["reason"] for e in events if e.kind == "status_changed"]
    assert moved == ["created from the dashboard"]


async def test_a_copilot_application_is_matched_and_queued_too(
    client: httpx.AsyncClient, db: AsyncSession, queue: FakeQueue
) -> None:
    job = await make_job(db, description=DESCRIPTION)
    job.apply_url = "https://www.linkedin.com/jobs/view/4478132678/"
    await db.flush()
    body = (await client.post("/api/applications", json={"job_id": str(job.id)})).json()
    assert (body["channel"], body["status"]) == ("copilot", "matched")
    assert f"tailor:{body['id']}" in queue.jobs


async def test_a_closed_job_cannot_be_applied_to(
    client: httpx.AsyncClient, db: AsyncSession, queue: FakeQueue
) -> None:
    job = await make_job(db, description=DESCRIPTION, closed=True)
    resp = await client.post("/api/applications", json={"job_id": str(job.id)})
    assert resp.status_code == 422
    assert resp.json() == {"detail": "this posting has closed", "code": "job_closed"}
    assert await db.scalar(select(func.count()).select_from(Application)) == 0
    assert queue.jobs == {}


async def test_the_application_is_made_even_when_the_queue_is_down(
    client: httpx.AsyncClient, db: AsyncSession, queue: FakeQueue, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def down(*args: object, **kwargs: object) -> None:
        raise ConnectionError("redis is down")

    monkeypatch.setattr(queue, "enqueue_job", down)
    job = await make_job(db, description=DESCRIPTION)
    resp = await client.post("/api/applications", json={"job_id": str(job.id)})
    assert resp.status_code == 201
    assert resp.json()["status"] == "matched"


@pytest.mark.parametrize(
    "apply_url",
    [
        "https://www.linkedin.com/jobs/view/4478132678/",
        "https://www.indeed.com/viewjob?jk=abc123",
        "https://mail.google.com/mail/u/0/#all/1a15baa263bafb04",
    ],
)
async def test_a_job_only_on_a_board_or_in_an_email_goes_to_the_copilot(
    client: httpx.AsyncClient, db: AsyncSession, apply_url: str
) -> None:
    job = await make_job(db, description=DESCRIPTION)
    job.apply_url = apply_url
    await db.flush()
    resp = await client.post("/api/applications", json={"job_id": str(job.id)})
    assert resp.json()["channel"] == "copilot"


async def test_a_job_on_the_companys_own_page_is_teky_to_fill_without_an_ats_posting(
    client: httpx.AsyncClient, db: AsyncSession
) -> None:
    job = await make_job(db, description=DESCRIPTION)
    job.apply_url = "https://constructivedialogue.recruitee.com/o/software-engineer-early-career"
    await db.flush()
    assert job.ats_job_id is None
    resp = await client.post("/api/applications", json={"job_id": str(job.id)})
    assert resp.json()["channel"] == "ats"


async def test_a_job_without_a_description_cannot_be_applied_to(
    client: httpx.AsyncClient, db: AsyncSession
) -> None:
    job = await make_job(db, description="Apply now!")
    resp = await client.post("/api/applications", json={"job_id": str(job.id)})
    assert resp.status_code == 422
    assert resp.json() == {
        "detail": f"job {job.id} has no description yet; add one first",
        "code": "needs_description",
    }


async def test_the_client_cannot_pick_the_channel(
    client: httpx.AsyncClient, db: AsyncSession
) -> None:
    job = await make_job(db)
    resp = await client.post("/api/applications", json={"job_id": str(job.id), "channel": "ats"})
    assert resp.status_code == 422
    assert resp.json()["code"] == "validation_error"


async def test_create_application_twice_conflicts(
    client: httpx.AsyncClient, db: AsyncSession
) -> None:
    job = await make_job(db, description=DESCRIPTION)
    first = await client.post("/api/applications", json={"job_id": str(job.id)})
    assert first.status_code == 201
    again = await client.post("/api/applications", json={"job_id": str(job.id)})
    assert again.status_code == 409
    assert again.json() == {
        "detail": f"job {job.id} already has an application",
        "code": "conflict",
        "application_id": first.json()["id"],
    }


@pytest.mark.parametrize(
    "finished",
    [ApplicationStatus.SUBMITTED, ApplicationStatus.REJECTED, ApplicationStatus.WITHDRAWN],
)
async def test_a_job_applied_to_before_can_be_applied_to_again(
    client: httpx.AsyncClient, db: AsyncSession, finished: ApplicationStatus
) -> None:
    job = await make_job(db, description=DESCRIPTION)
    first = await make_application(db, job, finished)

    again = await client.post("/api/applications", json={"job_id": str(job.id)})

    assert again.status_code == 201
    assert again.json()["id"] != str(first.id)
    assert again.json()["status"] == "matched"


async def test_create_application_for_missing_job(client: httpx.AsyncClient) -> None:
    resp = await client.post("/api/applications", json={"job_id": str(uuid.uuid4())})
    assert resp.status_code == 404
    assert set(resp.json()) == {"detail", "code"}


async def test_a_failed_request_keeps_the_tests_own_rows(
    client: httpx.AsyncClient, db: AsyncSession
) -> None:
    await make_job(db)
    resp = await client.post("/api/applications", json={"job_id": str(uuid.uuid4())})
    assert resp.status_code == 404
    assert await db.scalar(select(func.count()).select_from(Job)) == 1


async def test_get_application_not_found(client: httpx.AsyncClient) -> None:
    resp = await client.get(f"/api/applications/{uuid.uuid4()}")
    assert resp.status_code == 404


async def test_list_applications_by_status(client: httpx.AsyncClient, db: AsyncSession) -> None:
    await make_application(db, await make_job(db, "One"))
    matched = await make_application(db, await make_job(db, "Two"))
    await transition_application(db, matched, ApplicationStatus.MATCHED)

    resp = await client.get("/api/applications", params={"status": "matched"})
    body = resp.json()
    assert body["total"] == 1
    assert body["items"][0]["id"] == str(matched.id)
    assert (await client.get("/api/applications")).json()["total"] == 2


async def test_applications_list_most_recently_updated_first(
    client: httpx.AsyncClient, db: AsyncSession
) -> None:
    now = datetime.now(UTC)
    apps = [await make_application(db) for _ in range(3)]
    for age, app in zip((2, 0, 1), apps, strict=True):
        await db.execute(
            update(Application)
            .where(Application.id == app.id)
            .values(updated_at=now - timedelta(hours=age))
        )

    resp = await client.get("/api/applications")
    assert [a["id"] for a in resp.json()["items"]] == [str(apps[i].id) for i in (1, 2, 0)]


async def test_applications_paginate(client: httpx.AsyncClient, db: AsyncSession) -> None:
    for _ in range(3):
        await make_application(db)
    body = (await client.get("/api/applications", params={"limit": 2, "offset": 2})).json()
    assert (body["total"], len(body["items"])) == (3, 1)


async def test_list_applications_rejects_unknown_status(client: httpx.AsyncClient) -> None:
    resp = await client.get("/api/applications", params={"status": "bogus"})
    assert resp.status_code == 422


async def test_applications_embed_their_job(client: httpx.AsyncClient, db: AsyncSession) -> None:
    job = await make_job(
        db, "Platform Engineer", company="Globex", fit_score=0.75, description=DESCRIPTION
    )
    created = (await client.post("/api/applications", json={"job_id": str(job.id)})).json()
    summary = {
        "id": str(job.id),
        "title": "Platform Engineer",
        "company_id": str(job.company_id),
        "company_name": "Globex",
        "location": job.location,
        "apply_url": job.apply_url,
        "fit_score": 0.75,
    }

    assert created["job"] == summary
    assert (await client.get(f"/api/applications/{created['id']}")).json()["job"] == summary
    [listed] = (await client.get("/api/applications")).json()["items"]
    assert listed["job"] == summary


async def test_an_application_sent_outside_teky_only_takes_an_outcome(
    client: httpx.AsyncClient, db: AsyncSession
) -> None:
    app = await make_application(
        db, status=ApplicationStatus.SUBMITTED, channel=ApplicationChannel.OUTSIDE, resume=False
    )
    url = f"/api/applications/{app.id}"

    for action in ("tailor", "prepare", "handoff"):
        assert (await client.post(f"{url}/{action}")).status_code == 409, action
    resp = await client.patch(f"{url}/outcome", json={"outcome": "interview"})

    assert resp.status_code == 200
    assert (resp.json()["channel"], resp.json()["outcome"]) == ("outside", "interview")


SMARTRECRUITERS = "https://jobs.smartrecruiters.com/AcmeWidgets/744000099887766"


async def test_prepare_refuses_a_smartrecruiters_application(
    client: httpx.AsyncClient, db: AsyncSession, queue: FakeQueue
) -> None:
    other = await make_application(db, status=ApplicationStatus.NEEDS_HUMAN)
    app = await make_application(db, status=ApplicationStatus.NEEDS_HUMAN)
    (await db.get_one(Job, app.job_id)).apply_url = SMARTRECRUITERS
    await db.flush()

    refused = await client.post(f"/api/applications/{app.id}/prepare")
    handoff = await client.post(f"/api/applications/{app.id}/handoff")
    allowed = await client.post(f"/api/applications/{other.id}/prepare")

    assert (refused.status_code, handoff.status_code) == (409, 409)
    assert "Chrome" in refused.json()["detail"]
    assert "Chrome" in handoff.json()["detail"]
    assert allowed.status_code == 202


async def test_a_smartrecruiters_application_says_it_is_chrome_only(
    client: httpx.AsyncClient, db: AsyncSession
) -> None:
    app = await make_application(db, status=ApplicationStatus.PENDING_REVIEW)
    other = await make_application(db, status=ApplicationStatus.PENDING_REVIEW)
    (await db.get_one(Job, app.job_id)).apply_url = SMARTRECRUITERS
    await db.flush()

    assert (await client.get(f"/api/applications/{app.id}")).json()["chrome_only"] is True
    assert (await client.get(f"/api/applications/{other.id}")).json()["chrome_only"] is False
    listed = {
        i["id"]: i["chrome_only"] for i in (await client.get("/api/applications")).json()["items"]
    }
    assert listed == {str(app.id): True, str(other.id): False}


async def test_an_application_can_be_withdrawn(client: httpx.AsyncClient, db: AsyncSession) -> None:
    app = await make_application(
        db, status=ApplicationStatus.SUBMITTED, channel=ApplicationChannel.OUTSIDE, resume=False
    )

    resp = await client.post(f"/api/applications/{app.id}/withdraw")

    assert resp.status_code == 200
    assert resp.json()["status"] == "withdrawn"
    # Withdrawn is final.
    assert (await client.post(f"/api/applications/{app.id}/withdraw")).status_code == 409


async def test_practice_applications_are_listed_only_when_asked_for(
    client: httpx.AsyncClient, db: AsyncSession
) -> None:
    real = await make_application(db)
    practice = await make_application(db, practice=True)

    default = (await client.get("/api/applications")).json()
    assert [a["id"] for a in default["items"]] == [str(real.id)]
    assert default["items"][0]["practice"] is False
    shown = (await client.get("/api/applications", params={"practice": "true"})).json()
    assert [a["id"] for a in shown["items"]] == [str(practice.id)]
    assert shown["items"][0]["practice"] is True


async def test_a_practice_application_can_be_made_real(
    client: httpx.AsyncClient, db: AsyncSession
) -> None:
    app = await make_application(db, status=ApplicationStatus.TAILORED, practice=True)
    await transition_application(db, app, ApplicationStatus.PENDING_REVIEW)

    resp = await client.post(f"/api/applications/{app.id}/make-real")

    assert resp.status_code == 200
    assert (resp.json()["practice"], resp.json()["status"]) == (False, "pending_review")
    assert "made_real" in [e.kind for e in await events_for(db, app.id)]
    assert (await client.get("/api/applications")).json()["total"] == 1


async def test_creating_a_real_application_replaces_a_practice_run(
    client: httpx.AsyncClient, db: AsyncSession
) -> None:
    job = await make_job(db, fit_score=0.9, description=DESCRIPTION)
    practice = await make_application(db, job, ApplicationStatus.PENDING_REVIEW, practice=True)

    resp = await client.post("/api/applications", json={"job_id": str(job.id)})

    assert resp.status_code == 201
    assert resp.json()["practice"] is False
    assert (await client.get(f"/api/applications/{practice.id}")).json()["status"] == "withdrawn"
