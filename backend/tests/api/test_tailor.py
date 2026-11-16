import uuid
from pathlib import Path

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from teky.config import Settings
from teky.db.models import Application, ResumeVersion
from teky.domain.applications import ApplicationStatus
from teky.domain.enums import ResumeMode
from tests.clients import client_with
from tests.factories import events_for, make_application, make_job
from tests.fakes import FakeQueue

pytestmark = pytest.mark.db


@pytest.fixture
def api_settings(settings: Settings, tmp_path: Path) -> Settings:
    prefs = tmp_path / "preferences.yaml"
    prefs.write_text("titles: [Analyst]\n")
    return settings.model_copy(update={"preferences_path": prefs})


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


async def test_a_closed_posting_is_not_tailored_again(
    client: httpx.AsyncClient, db: AsyncSession, queue: FakeQueue
) -> None:
    job = await make_job(db, closed=True)
    app = await make_application(db, job, status=ApplicationStatus.MATCHED)
    resp = await client.post(f"/api/applications/{app.id}/tailor")
    assert resp.status_code == 422
    assert resp.json() == {"detail": "this posting has closed", "code": "job_closed"}
    assert queue.jobs == {}


async def test_a_closed_posting_keeps_its_resume_mode(
    client: httpx.AsyncClient, db: AsyncSession, queue: FakeQueue
) -> None:
    job = await make_job(db, closed=True)
    app = await make_application(db, job, status=ApplicationStatus.PENDING_REVIEW)
    resp = await client.put(f"/api/applications/{app.id}/resume-mode", json={"mode": "as_is"})
    assert resp.status_code == 422
    assert resp.json()["code"] == "job_closed"
    await db.refresh(app)
    assert app.resume_mode is None
    assert queue.jobs == {}


def _prefer(settings: Settings, mode: str) -> None:
    settings.preferences_path.write_text(f"titles: [Analyst]\nresume_mode: {mode}\n")


async def test_choosing_as_is_retailors_and_is_shown_on_the_application(
    client: httpx.AsyncClient, db: AsyncSession, queue: FakeQueue
) -> None:
    app = await make_application(db, status=ApplicationStatus.PENDING_REVIEW)

    resp = await client.put(f"/api/applications/{app.id}/resume-mode", json={"mode": "as_is"})

    assert resp.status_code == 200
    await db.refresh(app)
    assert resp.json() == {
        "application_id": str(app.id),
        "resume_mode": "as_is",
        "effective_mode": "as_is",
        "queued": True,
        # What the page watches to know when the new resume has landed.
        "updated_at": app.updated_at.isoformat().replace("+00:00", "Z"),
    }
    assert queue.jobs == {f"tailor:{app.id}": ("tailor", (str(app.id),))}
    shown = (await client.get(f"/api/applications/{app.id}")).json()
    assert shown["resume_mode"] == "as_is"
    [event] = [e for e in await events_for(db, app.id) if e.kind == "resume_mode_set"]
    assert event.payload == {"mode": "as_is"}


async def test_clearing_the_choice_follows_the_preferences(
    client: httpx.AsyncClient, db: AsyncSession, queue: FakeQueue, api_settings: Settings
) -> None:
    _prefer(api_settings, "as_is")
    app = await make_application(db, status=ApplicationStatus.MATCHED)
    app.resume_mode = ResumeMode.TAILORED
    await db.flush()

    resp = await client.put(f"/api/applications/{app.id}/resume-mode", json={"mode": None})

    assert resp.json()["resume_mode"] is None
    assert resp.json()["effective_mode"] == "as_is"
    assert resp.json()["queued"] is True
    await db.refresh(app)
    assert app.resume_mode is None


async def test_a_choice_that_changes_nothing_queues_nothing(
    client: httpx.AsyncClient, db: AsyncSession, queue: FakeQueue
) -> None:
    # Tailored by the preferences already, with a tailored resume attached.
    app = await make_application(db, status=ApplicationStatus.PENDING_REVIEW)

    resp = await client.put(f"/api/applications/{app.id}/resume-mode", json={"mode": "tailored"})

    assert resp.status_code == 200
    assert resp.json()["queued"] is False
    assert queue.jobs == {}
    await db.refresh(app)
    assert app.resume_mode is ResumeMode.TAILORED


async def test_a_resume_that_no_longer_fits_the_mode_is_remade(
    client: httpx.AsyncClient, db: AsyncSession, queue: FakeQueue, api_settings: Settings
) -> None:
    # Tailored before the preferences switched to as-is; the button asks for as-is again.
    _prefer(api_settings, "as_is")
    app = await make_application(db, status=ApplicationStatus.PENDING_REVIEW)

    resp = await client.put(f"/api/applications/{app.id}/resume-mode", json={"mode": "as_is"})

    assert resp.json()["queued"] is True


async def test_choosing_the_mode_already_in_force_queues_when_no_resume_is_attached(
    client: httpx.AsyncClient, db: AsyncSession, queue: FakeQueue, api_settings: Settings
) -> None:
    # An earlier tailored run failed, so nothing is attached and ingest won't retry it.
    _prefer(api_settings, "as_is")
    app = await make_application(db, status=ApplicationStatus.NEEDS_HUMAN)
    app.resume_version_id = None
    await db.flush()

    resp = await client.put(f"/api/applications/{app.id}/resume-mode", json={"mode": "as_is"})

    assert resp.json()["queued"] is True


async def test_switching_an_original_back_to_tailored_retailors(
    client: httpx.AsyncClient, db: AsyncSession, queue: FakeQueue
) -> None:
    app = await make_application(db, status=ApplicationStatus.PENDING_REVIEW)
    version = await db.get_one(ResumeVersion, app.resume_version_id)
    version.original = True
    app.resume_mode = ResumeMode.AS_IS
    await db.flush()

    resp = await client.put(f"/api/applications/{app.id}/resume-mode", json={"mode": "tailored"})

    assert resp.json()["queued"] is True
    assert (await client.get(f"/api/resume-versions/{version.id}")).json()["original"] is True


@pytest.mark.parametrize("status", [ApplicationStatus.TAILORED, ApplicationStatus.SUBMITTED])
async def test_resume_mode_conflicts_once_the_resume_is_settled(
    client: httpx.AsyncClient, db: AsyncSession, queue: FakeQueue, status: ApplicationStatus
) -> None:
    app = await make_application(db, status=status)

    resp = await client.put(f"/api/applications/{app.id}/resume-mode", json={"mode": "as_is"})

    assert resp.status_code == 409
    assert queue.jobs == {}
    assert (await db.get_one(Application, app.id)).resume_mode is None


async def test_resume_mode_missing_application_or_bad_mode(
    client: httpx.AsyncClient, db: AsyncSession, queue: FakeQueue
) -> None:
    missing = await client.put(
        f"/api/applications/{uuid.uuid4()}/resume-mode", json={"mode": "as_is"}
    )
    assert missing.status_code == 404
    app = await make_application(db, status=ApplicationStatus.MATCHED)
    bad = await client.put(f"/api/applications/{app.id}/resume-mode", json={"mode": "sideways"})
    assert bad.status_code == 422
    assert queue.jobs == {}


async def test_the_demo_keeps_the_resume_mode(settings: Settings) -> None:
    queue = FakeQueue()
    async with client_with(settings.model_copy(update={"demo": True}), queue) as c:
        resp = await c.put(f"/api/applications/{uuid.uuid4()}/resume-mode", json={"mode": "as_is"})
    assert resp.status_code == 409
    assert queue.jobs == {}
