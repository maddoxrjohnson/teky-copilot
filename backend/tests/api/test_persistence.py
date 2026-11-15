import httpx
import pytest
from asgi_lifespan import LifespanManager
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from teky.api.app import create_app
from teky.config import Settings
from teky.db.models import Application
from teky.domain.applications import ApplicationStatus
from tests.factories import DESCRIPTION, make_job
from tests.fakes import FakeQueue

pytestmark = pytest.mark.db


async def test_a_request_commits_through_the_real_session(
    settings: Settings, committed: async_sessionmaker[AsyncSession]
) -> None:
    async with committed() as session, session.begin():
        job_id = (await make_job(session, description=DESCRIPTION)).id

    app = create_app(settings, queue=FakeQueue())
    async with (
        LifespanManager(app) as manager,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=manager.app), base_url="http://localhost"
        ) as c,
    ):
        created = await c.post("/api/applications", json={"job_id": str(job_id)})
        assert created.status_code == 201
        # Withdrawing relies on the request session's own commit; creating commits by itself.
        withdrawn = await c.post(f"/api/applications/{created.json()['id']}/withdraw")
        assert withdrawn.status_code == 200
        missing = await c.post("/api/review-items/00000000-0000-0000-0000-000000000000/approve")
        assert missing.status_code == 404

    async with committed() as session:
        status = await session.scalar(
            select(Application.status).where(Application.job_id == job_id)
        )
    assert status is ApplicationStatus.WITHDRAWN
