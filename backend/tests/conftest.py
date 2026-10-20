import os
from collections.abc import AsyncIterator

import httpx
import pytest
from asgi_lifespan import LifespanManager

from teky.api.app import create_app
from teky.config import Settings


@pytest.fixture(scope="session")
def settings() -> Settings:
    return Settings(env="test", _env_file=None)  # type: ignore[call-arg]


@pytest.fixture
async def client(settings: Settings) -> AsyncIterator[httpx.AsyncClient]:
    app = create_app(settings)
    async with (
        LifespanManager(app) as manager,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=manager.app), base_url="http://test"
        ) as client,
    ):
        yield client


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    if os.environ.get("TEKY_TEST_DB"):
        return
    skip = pytest.mark.skip(reason="set TEKY_TEST_DB=1 with Postgres running")
    for item in items:
        if "db" in item.keywords:
            item.add_marker(skip)
