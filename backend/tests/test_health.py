import httpx
import pytest
from asgi_lifespan import LifespanManager

from teky.api.app import create_app
from teky.config import Settings


@pytest.mark.db
async def test_health_ok(client: httpx.AsyncClient) -> None:
    resp = await client.get("/health")
    assert resp.status_code == 200
    assert resp.json()["database"] is True


async def test_health_degraded_when_db_unreachable(settings: Settings) -> None:
    broken = settings.model_copy(
        update={"database_url": "postgresql+asyncpg://nobody:x@127.0.0.1:1/none"}
    )
    app = create_app(broken)
    async with (
        LifespanManager(app) as manager,
        httpx.AsyncClient(transport=httpx.ASGITransport(app=manager.app), base_url="http://t") as c,
    ):
        resp = await c.get("/health")
    assert resp.status_code == 503
    assert resp.json()["status"] == "degraded"
