import uuid

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from teky.domain.applications import ApplicationStatus
from tests.factories import make_application
from tests.fakes import FakeQueue

pytestmark = pytest.mark.db


@pytest.mark.parametrize(
    "status",
    [ApplicationStatus.MATCHED, ApplicationStatus.PENDING_REVIEW, ApplicationStatus.NEEDS_HUMAN],
)
async def test_tailor_enqueues_a_job(
    client: httpx.AsyncClient, db: AsyncSession, queue: FakeQueue, status: ApplicationStatus
) -> None:
    app = await make_application(db, status=status)
    resp = await client.post(f"/api/applications/{app.id}/tailor")
    assert resp.status_code == 202
    assert resp.json() == {"application_id": str(app.id), "queued": True}
    assert queue.jobs == {f"tailor:{app.id}": ("tailor", (str(app.id),))}


async def test_tailor_twice_reports_the_job_already_queued(
    client: httpx.AsyncClient, db: AsyncSession, queue: FakeQueue
) -> None:
    app = await make_application(db, status=ApplicationStatus.MATCHED)
    await client.post(f"/api/applications/{app.id}/tailor")
    again = await client.post(f"/api/applications/{app.id}/tailor")
    assert again.status_code == 202
    assert again.json()["queued"] is False
    assert len(queue.jobs) == 1


@pytest.mark.parametrize(
    "status",
    [ApplicationStatus.DISCOVERED, ApplicationStatus.TAILORED, ApplicationStatus.SUBMITTED],
)
async def test_tailor_conflicts_outside_matched_and_review(
    client: httpx.AsyncClient, db: AsyncSession, queue: FakeQueue, status: ApplicationStatus
) -> None:
    app = await make_application(db, status=status)
    resp = await client.post(f"/api/applications/{app.id}/tailor")
    assert resp.status_code == 409
    assert resp.json()["code"] == "conflict"
    assert queue.jobs == {}


async def test_tailor_missing_application(client: httpx.AsyncClient, queue: FakeQueue) -> None:
    resp = await client.post(f"/api/applications/{uuid.uuid4()}/tailor")
    assert resp.status_code == 404
    assert queue.jobs == {}
