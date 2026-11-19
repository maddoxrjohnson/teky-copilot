from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
import respx

from teky.config import Settings
from teky.domain.enums import JobSource, Workplace
from teky.http import create_http_client
from teky.ingest.feeds import FEEDS
from teky.ingest.feeds.readme import posted_at
from teky.ingest.feeds.speedyapply import INTERNSHIPS, NEW_GRAD
from teky.preferences import Preferences

FIXTURES = Path(__file__).parents[2] / "fixtures/feeds/speedyapply"
NOW = datetime(2026, 11, 19, 12, tzinfo=UTC)
PREFS = Preferences(titles=["Software Engineer"])


def readme(name: str) -> str:
    return (FIXTURES / f"{name}.md").read_text()


async def no_sleep(seconds: float) -> None:
    pass


@pytest.fixture
async def http(settings: Settings) -> AsyncIterator[httpx.AsyncClient]:
    async with create_http_client(settings, sleep=no_sleep) as client:
        yield client


def everything(settings: Settings) -> Settings:
    return settings.model_copy(update={"feed_first_run_days": 365})


def test_both_feeds_are_registered() -> None:
    assert FEEDS["speedyapply_new_grad"] is NEW_GRAD
    assert FEEDS["speedyapply_internships"] is INTERNSHIPS
    assert not NEW_GRAD.internships
    assert INTERNSHIPS.internships


async def test_speedyapply_new_grad_parses_fixture(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    route = respx_mock.get(NEW_GRAD.url).respond(
        200, text=readme("new_grad"), headers={"ETag": '"abc"'}
    )

    fetched = await NEW_GRAD.fetch(http, everything(settings), PREFS, cursor={}, now=NOW)

    assert route.call_count == 1
    by_title = {(p.company_name, p.title): p for p in fetched.postings}
    # All three tables are read; the closed row is not.
    assert len(by_title) == 18
    assert ("Example Systems", "Software Engineer - Platform") not in by_title
    assert ("Five Rings", "LINK 2027: Software Development Intensive Program") in by_title
    twitch = by_title["Twitch", "Software Engineer I - Commerce"]
    link = "https://job-boards.greenhouse.io/twitch/jobs/8949388002"
    assert twitch.apply_url == link
    assert twitch.source is JobSource.AGGREGATOR
    assert twitch.location == "San Francisco, CA"
    assert twitch.posted_at == NOW
    assert twitch.raw == {"via": "feed", "feed": "speedyapply_new_grad", "link": link}
    assert twitch.external_id.startswith("speedyapply_new_grad:")
    smx = by_title["SMX", "Cloud Analyst - Secret - 4495"]
    assert smx.posted_at == NOW - timedelta(days=119)
    assert by_title["Example Systems", "Software Engineer"].workplace is Workplace.REMOTE
    assert fetched.cursor == {"etag": '"abc"', "seen_through": int(NOW.timestamp())}


async def test_speedyapply_ids_stay_the_same_between_reads(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    respx_mock.get(NEW_GRAD.url).respond(200, text=readme("new_grad"))

    first = await NEW_GRAD.fetch(http, settings, PREFS, cursor={}, now=NOW)
    later = await NEW_GRAD.fetch(http, settings, PREFS, cursor={}, now=NOW + timedelta(hours=1))

    assert {p.external_id for p in first.postings} == {p.external_id for p in later.postings}


async def test_speedyapply_internships_parses_fixture(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    respx_mock.get(INTERNSHIPS.url).respond(200, text=readme("internships"))

    fetched = await INTERNSHIPS.fetch(http, settings, PREFS, cursor={}, now=NOW)

    # A first run looks back a week: from Meta, 8 days old, on they stay out.
    assert len(fetched.postings) == 6
    assert all(p.raw["internship"] is True for p in fetched.postings)
    assert "Appian" not in {p.company_name for p in fetched.postings}


async def test_speedyapply_reads_back_a_few_days_from_its_cursor(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    respx_mock.get(NEW_GRAD.url).respond(200, text=readme("new_grad"))
    yesterday = int((NOW - timedelta(days=1)).timestamp())

    fetched = await NEW_GRAD.fetch(
        http, settings, PREFS, cursor={"seen_through": yesterday}, now=NOW
    )

    titles = {p.title for p in fetched.postings}
    # Four days back from the last read: 4 days old comes in, 119 doesn't.
    assert "Software Engineer I - Payments" in titles
    assert "Cloud Analyst - Secret - 4495" not in titles


async def test_speedyapply_unchanged_file_is_not_downloaded_again(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    route = respx_mock.get(NEW_GRAD.url).respond(304)
    cursor = {"etag": '"abc"', "seen_through": 1795045790}

    fetched = await NEW_GRAD.fetch(http, settings, PREFS, cursor=cursor, now=NOW)

    assert route.calls.last.request.headers["If-None-Match"] == '"abc"'
    assert fetched.postings == []
    assert fetched.cursor == cursor


def test_an_absurd_age_is_no_date() -> None:
    assert posted_at("99999999999d", NOW) is None
    assert posted_at("99999999999y", NOW) is None
    assert posted_at("3d", NOW) == NOW - timedelta(days=3)
