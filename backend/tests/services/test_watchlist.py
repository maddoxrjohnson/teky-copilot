from collections.abc import AsyncIterator

import httpx
import pytest
import respx
from sqlalchemy.ext.asyncio import AsyncSession

from teky.config import Settings
from teky.http import create_http_client
from teky.services.jobs import upsert_company
from teky.services.watchlist import name_from_url, sync_preference_companies
from tests.api.test_watchlist import mock_greenhouse_board
from tests.ats.conftest import no_sleep

pytestmark = pytest.mark.db


@pytest.fixture
async def http(settings: Settings) -> AsyncIterator[httpx.AsyncClient]:
    fast = settings.model_copy(update={"http_requests_per_second": 1000.0, "http_burst": 100})
    async with create_http_client(fast, sleep=no_sleep) as client:
        yield client


@pytest.mark.parametrize(
    ("url", "name"),
    [
        ("https://www.acme.example/careers", "Acme"),
        ("https://careers.globex.example/", "Globex"),
        ("https://boards.greenhouse.io/acme-robotics", "Acme Robotics"),
        ("https://jobs.lever.co/initech", "Initech"),
    ],
)
def test_name_from_url(url: str, name: str) -> None:
    assert name_from_url(url) == name


async def test_new_entries_are_added_and_known_ones_left_alone(
    db: AsyncSession, http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    mock_greenhouse_board(respx_mock, "acmerobotics", "Acme Robotics")
    known = await upsert_company(db, "Globex Corp")
    known.watched = False
    known.watch_source = "user"
    await db.flush()

    added = await sync_preference_companies(
        db, http, settings, ["Acme Robotics", "Globex Corp", "globex corp"]
    )

    assert added == 1
    await db.refresh(known)
    assert known.watched is False
    acme = await upsert_company(db, "Acme Robotics")
    assert (acme.watched, acme.watch_source, acme.ats_slug) == (True, "user", "acmerobotics")
