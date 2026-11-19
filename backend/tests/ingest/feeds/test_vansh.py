import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx

from teky.config import Settings
from teky.domain.enums import JobSource
from teky.domain.jobs import aggregator_link
from teky.http import create_http_client
from teky.ingest.feeds import FEEDS
from teky.ingest.feeds.simplify import VANSH_INTERNSHIPS, VANSH_NEW_GRAD
from teky.preferences import Preferences

FIXTURES = Path(__file__).parents[2] / "fixtures/feeds/vansh"
NOW = datetime(2026, 11, 19, 12, tzinfo=UTC)
PREFS = Preferences(titles=["Software Engineer"])


def listings(name: str) -> list[dict[str, Any]]:
    return list(json.loads((FIXTURES / f"{name}.json").read_text()))


async def no_sleep(seconds: float) -> None:
    pass


@pytest.fixture
async def http(settings: Settings) -> AsyncIterator[httpx.AsyncClient]:
    async with create_http_client(settings, sleep=no_sleep) as client:
        yield client


def test_both_feeds_are_registered() -> None:
    assert FEEDS["vansh_new_grad"] is VANSH_NEW_GRAD
    assert FEEDS["vansh_internships"] is VANSH_INTERNSHIPS
    assert VANSH_NEW_GRAD.url == (
        "https://raw.githubusercontent.com/vanshb03/New-Grad-2027/dev/.github/scripts/listings.json"
    )
    assert not VANSH_NEW_GRAD.internships
    assert VANSH_INTERNSHIPS.internships


async def test_vansh_new_grad_parses_fixture(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    respx_mock.get(VANSH_NEW_GRAD.url).respond(
        200, json=listings("new_grad"), headers={"ETag": '"abc"'}
    )

    fetched = await VANSH_NEW_GRAD.fetch(http, settings, PREFS, cursor={}, now=NOW)

    by_id = {p.external_id: p for p in fetched.postings}
    # A week back: closed listings and those from the spring stay out.
    assert len(by_id) == 12
    assert "vansh_new_grad:4bbbf732-35b2-45f5-9c77-3d3536bef7f0" not in by_id
    assert "Qualcomm" not in {p.company_name for p in fetched.postings}
    adyen = next(p for p in fetched.postings if p.company_name == "Adyen")
    assert adyen.apply_url.startswith("https://go.vansh.nyc/")
    assert aggregator_link(adyen.apply_url)
    assert adyen.source is JobSource.AGGREGATOR
    assert adyen.location == "Chicago, IL"
    assert adyen.raw == {"via": "feed", "feed": "vansh_new_grad", "link": adyen.apply_url}
    assert fetched.cursor == {"etag": '"abc"', "seen_through": 1795062105}


async def test_vansh_internships_parses_fixture(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    respx_mock.get(VANSH_INTERNSHIPS.url).respond(200, json=listings("internships"))

    fetched = await VANSH_INTERNSHIPS.fetch(http, settings, PREFS, cursor={}, now=NOW)

    assert len(fetched.postings) == 8
    assert all(p.raw["internship"] is True for p in fetched.postings)
    assert all(p.external_id.startswith("vansh_internships:") for p in fetched.postings)


async def test_vansh_first_run_looks_back_only_so_far(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    respx_mock.get(VANSH_NEW_GRAD.url).respond(200, json=listings("new_grad"))
    day = settings.model_copy(update={"feed_first_run_days": 1})

    fetched = await VANSH_NEW_GRAD.fetch(http, day, PREFS, cursor={}, now=NOW)

    names = {p.company_name for p in fetched.postings}
    # Raytheon, updated 11-18 at 21:52, comes in; Micron, at 03:20 that day, does not.
    assert "Raytheon Technologies" in names
    assert "Micron Technology" not in names
