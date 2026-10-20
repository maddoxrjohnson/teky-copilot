import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from teky.config import Settings
from teky.http import create_http_client

FIXTURES = Path(__file__).parents[1] / "fixtures/ats"


def fixture(name: str) -> Any:
    return json.loads((FIXTURES / name).read_text())


async def no_sleep(seconds: float) -> None:
    pass


@pytest.fixture
async def http(settings: Settings) -> AsyncIterator[httpx.AsyncClient]:
    fast = settings.model_copy(update={"http_requests_per_second": 1000.0, "http_burst": 100})
    async with create_http_client(fast, sleep=no_sleep) as client:
        yield client
