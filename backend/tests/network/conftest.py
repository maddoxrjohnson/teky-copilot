from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest

from teky.config import Settings
from teky.http import create_http_client

FIXTURES = Path(__file__).parents[1] / "fixtures/contacts"


def page(name: str) -> str:
    return (FIXTURES / name).read_text()


def html(body: str) -> httpx.Response:
    return httpx.Response(200, text=body, headers={"content-type": "text/html; charset=utf-8"})


async def no_sleep(seconds: float) -> None:
    pass


class FakeMx:
    """DNS stand-in: domains map to whether they take mail; anything else has no answer."""

    def __init__(self, answers: dict[str, bool | None] | None = None) -> None:
        self.answers = answers or {}
        self.asked: list[str] = []

    async def __call__(self, domain: str) -> bool | None:
        self.asked.append(domain)
        return self.answers.get(domain)


@pytest.fixture
async def http(settings: Settings) -> AsyncIterator[httpx.AsyncClient]:
    fast = settings.model_copy(update={"http_requests_per_second": 1000.0, "http_burst": 100})
    async with create_http_client(fast, sleep=no_sleep) as client:
        yield client
