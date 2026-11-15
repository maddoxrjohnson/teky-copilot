from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx
from asgi_lifespan import LifespanManager

from teky.api.app import create_app
from teky.config import Settings
from teky.llm.base import LLM
from tests.fakes import FakeQueue


@asynccontextmanager
async def client_with(
    settings: Settings, queue: FakeQueue | None = None, llm: LLM | None = None
) -> AsyncIterator[httpx.AsyncClient]:
    app = create_app(settings, queue=queue or FakeQueue(), llm=llm)
    async with (
        LifespanManager(app) as manager,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=manager.app), base_url="http://localhost"
        ) as c,
    ):
        yield c
