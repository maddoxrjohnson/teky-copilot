from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
import respx

from teky.config import Settings
from teky.domain.enums import JobSource, Workplace
from teky.domain.jobs import aggregator_link
from teky.http import create_http_client
from teky.ingest.feeds import FEEDS
from teky.ingest.feeds.jobright import (
    BUSINESS_ANALYST,
    BUSINESS_ANALYST_INTERNSHIPS,
    CONSULTANT,
    CONSULTANT_INTERNSHIPS,
    _posted,
)
from teky.preferences import Preferences

FIXTURES = Path(__file__).parents[2] / "fixtures/feeds/jobright"
NOW = datetime(2026, 11, 19, 12, tzinfo=UTC)
PREFS = Preferences(titles=["Business Analyst"])
ALL = (BUSINESS_ANALYST, CONSULTANT, BUSINESS_ANALYST_INTERNSHIPS, CONSULTANT_INTERNSHIPS)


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


def test_the_four_lists_are_registered() -> None:
    assert [FEEDS[feed.name] for feed in ALL] == list(ALL)
    assert [feed.internships for feed in ALL] == [False, False, True, True]
    assert BUSINESS_ANALYST.url == (
        "https://raw.githubusercontent.com/jobright-ai/2026-Business-Analyst-New-Grad/master/README.md"
    )


async def test_jobright_business_analyst_parses_fixture(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    respx_mock.get(BUSINESS_ANALYST.url).respond(
        200, text=readme("business_analyst"), headers={"ETag": '"abc"'}
    )

    fetched = await BUSINESS_ANALYST.fetch(http, everything(settings), PREFS, cursor={}, now=NOW)

    by_id = {p.external_id: p for p in fetched.postings}
    assert len(by_id) == 10
    axon = by_id["jobright_business_analyst:6afe33f8f3e7976cc610d0a9"]
    link = (
        "https://jobright.ai/jobs/info/6afe33f8f3e7976cc610d0a9"
        "?utm_campaign=Business%20Analyst&utm_source=1103"
    )
    assert axon.company_name == "Axon"
    assert axon.title == "Business Analyst I"
    assert axon.location == "Boston, MA, United States"
    assert axon.workplace is Workplace.HYBRID
    assert axon.posted_at == datetime(2026, 11, 18, tzinfo=UTC)
    assert axon.source is JobSource.AGGREGATOR
    # Its link is jobright's own page, which Teky never opens.
    assert axon.apply_url == link
    assert aggregator_link(axon.apply_url)
    assert axon.raw == {"via": "feed", "feed": "jobright_business_analyst", "link": link}
    # "↳" is the company of the row above.
    second = by_id["jobright_business_analyst:6afe01ca758942b6422b6778"]
    assert second.company_name == "First Citizens Bank"
    assert second.workplace is Workplace.REMOTE
    assert by_id["jobright_business_analyst:6ad90a14b0725dc268dd9206"].company_name == (
        "Public Consulting Group"
    )
    assert fetched.cursor == {"etag": '"abc"', "seen_through": int(NOW.timestamp())}


async def test_jobright_consultant_parses_fixture(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    respx_mock.get(CONSULTANT.url).respond(200, text=readme("consultant"))

    fetched = await CONSULTANT.fetch(http, everything(settings), PREFS, cursor={}, now=NOW)

    assert len(fetched.postings) == 8
    oracle = [p for p in fetched.postings if p.company_name == "Oracle"]
    assert {p.title for p in oracle} == {
        "Adoption Consultant (IC1)",
        "Consulting Project Senior Consultant",
    }
    assert len(oracle) == 4


async def test_jobright_internships_parse_fixture(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    for feed, fixture in [
        (BUSINESS_ANALYST_INTERNSHIPS, "business_analyst_internships"),
        (CONSULTANT_INTERNSHIPS, "consultant_internships"),
    ]:
        respx_mock.get(feed.url).respond(200, text=readme(fixture))

        fetched = await feed.fetch(http, everything(settings), PREFS, cursor={}, now=NOW)

        assert len(fetched.postings) == 5
        assert all(p.raw["internship"] is True for p in fetched.postings)
        assert all(aggregator_link(p.apply_url) for p in fetched.postings)


async def test_jobright_reads_its_whole_week_again_after_a_read(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    respx_mock.get(BUSINESS_ANALYST.url).respond(200, text=readme("business_analyst"))
    yesterday = int((NOW - timedelta(days=1)).timestamp())

    fetched = await BUSINESS_ANALYST.fetch(
        http, settings, PREFS, cursor={"seen_through": yesterday}, now=NOW
    )

    # A job dated six days before the last read can still be new to the list.
    ids = {p.external_id.split(":", 1)[1] for p in fetched.postings}
    assert "6ae39d03c3139b475b5aeb77" in ids
    assert len(ids) == 10


async def test_jobright_first_read_takes_only_the_first_run_days(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    respx_mock.get(BUSINESS_ANALYST.url).respond(200, text=readme("business_analyst"))
    two_days = settings.model_copy(update={"feed_first_run_days": 2})

    fetched = await BUSINESS_ANALYST.fetch(http, two_days, PREFS, cursor={}, now=NOW)

    assert {p.posted_at for p in fetched.postings} == {datetime(2026, 11, 18, tzinfo=UTC)}
    assert len(fetched.postings) == 8


async def test_jobright_skips_an_unchanged_list(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    route = respx_mock.get(BUSINESS_ANALYST.url).respond(304)
    cursor = {"etag": '"abc"', "seen_through": 1}

    fetched = await BUSINESS_ANALYST.fetch(http, settings, PREFS, cursor=cursor, now=NOW)

    assert fetched.postings == []
    assert fetched.cursor == cursor
    assert route.calls.last.request.headers["If-None-Match"] == '"abc"'


def test_a_date_without_a_year_is_the_latest_one_not_ahead() -> None:
    assert _posted("Nov 18", NOW) == datetime(2026, 11, 18, tzinfo=UTC)
    assert _posted("Nov 20", NOW) == datetime(2026, 11, 20, tzinfo=UTC)
    new_year = datetime(2027, 1, 2, tzinfo=UTC)
    assert _posted("Dec 30", new_year) == datetime(2026, 12, 30, tzinfo=UTC)
    assert _posted("Feb 29", new_year) is None
    new_years_eve = datetime(2026, 12, 31, 12, tzinfo=UTC)
    assert _posted("Jan 1", new_years_eve) == datetime(2027, 1, 1, tzinfo=UTC)
    assert _posted("Dec 30", new_years_eve) == datetime(2026, 12, 30, tzinfo=UTC)
    assert _posted("Date unknown", NOW) is None
