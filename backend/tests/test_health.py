import httpx
import pytest
from asgi_lifespan import LifespanManager
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from teky.api.app import create_app
from teky.config import Settings
from teky.db.models import Company
from teky.services.jobs import upsert_company
from tests.fakes import FakeQueue


@pytest.mark.db
async def test_health_ok(client: httpx.AsyncClient) -> None:
    resp = await client.get("/health")
    assert resp.status_code == 200
    assert resp.json()["database"] is True


async def test_health_degraded_when_db_unreachable(settings: Settings) -> None:
    broken = settings.model_copy(
        update={"database_url": "postgresql+asyncpg://nobody:x@127.0.0.1:1/none"}
    )
    app = create_app(broken, queue=FakeQueue())
    async with (
        LifespanManager(app) as manager,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=manager.app), base_url="http://localhost"
        ) as c,
    ):
        resp = await c.get("/health")
    assert resp.status_code == 503
    assert resp.json()["status"] == "degraded"


@pytest.mark.db
async def test_api_shares_the_rolled_back_test_session(
    client: httpx.AsyncClient, db: AsyncSession
) -> None:
    await upsert_company(db, "Visible To The App")
    resp = await client.get("/health")
    assert resp.status_code == 200
    assert await db.scalar(select(Company.name)) == "Visible To The App"


def test_health_declares_its_503(settings: Settings) -> None:
    responses = create_app(settings, queue=FakeQueue()).openapi()["paths"]["/health"]["get"][
        "responses"
    ]
    assert responses["503"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/Health"
    }
