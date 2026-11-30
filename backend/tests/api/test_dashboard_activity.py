from collections.abc import AsyncIterator
from datetime import timedelta
from typing import Any

import httpx
import pytest
from asgi_lifespan import LifespanManager

from teky.api.app import create_app
from teky.config import Settings
from teky.llm.fake import FakeLLM
from teky.services.busy import WEB_ACTIVE_KEY
from tests.fakes import FakeQueue


class FakeRedis:
    def __init__(self, *, down: bool = False) -> None:
        self.down = down
        self.values: dict[str, Any] = {}

    async def set(self, key: str, value: str, ex: timedelta | None = None) -> None:
        if self.down:
            raise ConnectionError("redis is down")
        self.values[key] = value


async def app_client(settings: Settings, redis: FakeRedis) -> AsyncIterator[httpx.AsyncClient]:
    app = create_app(settings, queue=FakeQueue(), llm=FakeLLM())
    async with LifespanManager(app) as manager:
        app.state.redis = redis
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=manager.app), base_url="http://localhost"
        ) as client:
            yield client


@pytest.fixture
def redis() -> FakeRedis:
    return FakeRedis()


@pytest.fixture
async def client(settings: Settings, redis: FakeRedis) -> AsyncIterator[httpx.AsyncClient]:
    async for client in app_client(settings, redis):
        yield client


async def test_a_dashboard_write_marks_activity(
    client: httpx.AsyncClient, redis: FakeRedis
) -> None:
    response = await client.post("/api/ingest/run")
    assert response.status_code == 202
    assert WEB_ACTIVE_KEY in redis.values


async def test_a_write_the_guards_refuse_does_not(
    client: httpx.AsyncClient, redis: FakeRedis
) -> None:
    response = await client.post("/api/ingest/run", headers={"origin": "https://evil.example"})
    assert response.status_code == 403
    assert redis.values == {}


async def test_a_read_does_not(client: httpx.AsyncClient, redis: FakeRedis) -> None:
    await client.get("/api/nowhere")
    assert redis.values == {}


@pytest.mark.parametrize("path", ["/api/copilot/nowhere", "/api/harness/nowhere"])
async def test_extension_and_harness_writes_do_not(
    client: httpx.AsyncClient, redis: FakeRedis, path: str
) -> None:
    await client.post(path, json={})
    assert redis.values == {}


async def test_redis_down_does_not_break_the_request(settings: Settings) -> None:
    async for client in app_client(settings, FakeRedis(down=True)):
        response = await client.post("/api/ingest/run")
        assert response.status_code == 202
