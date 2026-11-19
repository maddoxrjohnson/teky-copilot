import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx

from teky.config import Settings
from teky.domain.enums import JobSource, Workplace
from teky.http import create_http_client
from teky.ingest.feeds import FEEDS
from teky.ingest.feeds.simplify import INTERNSHIPS, NEW_GRAD
from teky.preferences import Preferences

FIXTURES = Path(__file__).parents[2] / "fixtures/feeds/simplify"
NOW = datetime(2026, 11, 19, 12, tzinfo=UTC)
PREFS = Preferences(titles=["Software Engineer"], locations=["Austin, TX"])


def listings(name: str) -> list[dict[str, Any]]:
    return list(json.loads((FIXTURES / f"{name}.json").read_text()))


async def no_sleep(seconds: float) -> None:
    pass


@pytest.fixture
async def http(settings: Settings) -> AsyncIterator[httpx.AsyncClient]:
    async with create_http_client(settings, sleep=no_sleep) as client:
        yield client


def everything(settings: Settings) -> Settings:
    # The fixture's listings go back months; a first run normally looks back a week.
    return settings.model_copy(update={"feed_first_run_days": 365})


def test_both_feeds_are_registered() -> None:
    assert FEEDS["simplify_new_grad"] is NEW_GRAD
    assert FEEDS["simplify_internships"] is INTERNSHIPS
    assert not NEW_GRAD.internships
    assert INTERNSHIPS.internships


async def test_new_grad_parses_fixture(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    route = respx_mock.get(NEW_GRAD.url).respond(
        200, json=listings("new_grad"), headers={"ETag": '"abc"'}
    )

    fetched = await NEW_GRAD.fetch(http, everything(settings), PREFS, cursor={}, now=NOW)

    assert route.call_count == 1
    by_id = {p.external_id: p for p in fetched.postings}
    # Closed and hidden listings stay in the file; only open ones come in.
    assert len(by_id) == 13
    assert "simplify_new_grad:9eb1a3ac-7af9-4e50-bab3-febf4979f053" not in by_id
    assert "simplify_new_grad:721109b1-f8d7-4e4a-a9ca-e7d8f9bde744" not in by_id
    adyen = by_id["simplify_new_grad:3731ea17-7b7f-45a8-9f5e-995882d14ed6"]
    assert adyen.company_name == "Adyen"
    assert adyen.title == "Junior Full-Stack Developer - Docs Experience Engineering Team"
    assert adyen.apply_url == "https://job-boards.greenhouse.io/adyen/jobs/8068230"
    assert adyen.source is JobSource.AGGREGATOR
    assert adyen.location == "Chicago, IL"
    assert adyen.posted_at == datetime.fromtimestamp(1795016524, UTC)
    assert adyen.raw == {
        "via": "feed",
        "feed": "simplify_new_grad",
        "link": "https://job-boards.greenhouse.io/adyen/jobs/8068230",
        "category": "Software",
    }
    # Of several places, the one the user most wants is kept.
    amazon = next(p for p in fetched.postings if p.company_name == "Amazon")
    assert amazon.location == "Austin, TX"
    assert fetched.cursor == {"etag": '"abc"', "seen_through": 1795045892}


async def test_internships_are_marked(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    respx_mock.get(INTERNSHIPS.url).respond(200, json=listings("internships"))

    fetched = await INTERNSHIPS.fetch(http, everything(settings), PREFS, cursor={}, now=NOW)

    assert len(fetched.postings) == 11
    assert all(p.raw["internship"] is True for p in fetched.postings)
    assert all(p.raw["feed"] == "simplify_internships" for p in fetched.postings)


async def test_feed_reads_back_a_few_days_from_its_cursor(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    respx_mock.get(NEW_GRAD.url).respond(200, json=listings("new_grad"))

    fetched = await NEW_GRAD.fetch(
        http, settings, PREFS, cursor={"seen_through": 1795040000}, now=NOW
    )

    # Three days back: Sony (posted 11-16) comes in, CACI (updated in September) doesn't.
    names = {p.company_name for p in fetched.postings}
    assert "Sony Pictures Imageworks" in names
    assert "CACI" not in names
    assert fetched.cursor["seen_through"] == 1795045892


async def test_a_listing_dated_earlier_than_the_last_run_is_still_read(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    # Simplify dates a listing at midnight, so one added at 15:30 looks older than a 14:53 run.
    midnight = int(datetime(2026, 11, 19, tzinfo=UTC).timestamp())
    listing = listings("new_grad")[0] | {"date_posted": midnight, "date_updated": midnight}
    respx_mock.get(NEW_GRAD.url).respond(200, json=[listing])
    last_run = int(datetime(2026, 11, 19, 10, tzinfo=UTC).timestamp())

    fetched = await NEW_GRAD.fetch(
        http, settings, PREFS, cursor={"seen_through": last_run}, now=NOW
    )

    assert len(fetched.postings) == 1


async def test_a_listing_updated_since_is_read_however_old(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    # GIRO's was posted in October and updated on 11-18, as listings that reopen are.
    respx_mock.get(NEW_GRAD.url).respond(200, json=listings("new_grad"))

    fetched = await NEW_GRAD.fetch(
        http, settings, PREFS, cursor={"seen_through": 1795040000}, now=NOW
    )

    assert "GIRO" in {p.company_name for p in fetched.postings}


async def test_a_date_in_milliseconds_does_not_freeze_the_feed(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    wrong = listings("new_grad")[0] | {"date_posted": 1795045790000, "date_updated": 1795045790000}
    respx_mock.get(NEW_GRAD.url).respond(200, json=[wrong, *listings("new_grad")])

    fetched = await NEW_GRAD.fetch(http, settings, PREFS, cursor={}, now=NOW)

    assert fetched.cursor["seen_through"] == int(NOW.timestamp())
    later = await NEW_GRAD.fetch(http, settings, PREFS, cursor=fetched.cursor, now=NOW)
    assert "Zoox" in {p.company_name for p in later.postings}


async def test_a_feed_switched_back_on_reads_only_so_far_back(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    respx_mock.get(NEW_GRAD.url).respond(200, json=listings("new_grad"))
    day = settings.model_copy(update={"feed_first_run_days": 1})
    month_ago = int((NOW - timedelta(days=30)).timestamp())

    fetched = await NEW_GRAD.fetch(http, day, PREFS, cursor={"seen_through": month_ago}, now=NOW)

    assert "Sony Pictures Imageworks" not in {p.company_name for p in fetched.postings}
    assert "Zoox" in {p.company_name for p in fetched.postings}


async def test_a_first_run_looks_back_only_so_far(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    respx_mock.get(NEW_GRAD.url).respond(200, json=listings("new_grad"))
    day = settings.model_copy(update={"feed_first_run_days": 1})

    fetched = await NEW_GRAD.fetch(http, day, PREFS, cursor={}, now=NOW)

    assert {p.company_name for p in fetched.postings} == {
        "Adyen",
        "Altamira Technologies",
        "Example Systems",
        "GIRO",
        "Garmin",
        "Kira Learning",
        "Lawrence Livermore National Laboratory (LLNL)",
        "Zoox",
    }


async def test_an_unchanged_file_is_not_downloaded_again(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    route = respx_mock.get(NEW_GRAD.url).respond(304)
    cursor = {"etag": '"abc"', "seen_through": 1795045790}

    fetched = await NEW_GRAD.fetch(http, settings, PREFS, cursor=cursor, now=NOW)

    assert route.calls.last.request.headers["If-None-Match"] == '"abc"'
    assert fetched.postings == []
    assert fetched.cursor == cursor


async def test_remote_listings_say_so(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    listing = listings("new_grad")[0] | {"locations": ["Remote in USA"]}
    respx_mock.get(NEW_GRAD.url).respond(200, json=[listing])

    fetched = await NEW_GRAD.fetch(http, everything(settings), PREFS, cursor={}, now=NOW)

    assert fetched.postings[0].workplace is Workplace.REMOTE
