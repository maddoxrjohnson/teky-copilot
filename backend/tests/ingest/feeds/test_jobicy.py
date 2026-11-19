import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx

from teky.config import Settings
from teky.domain.enums import JobSource, Workplace
from teky.domain.jobs import aggregator_link
from teky.http import create_http_client
from teky.ingest.feeds import FEEDS
from teky.ingest.feeds.jobicy import API, JOBICY, queries
from teky.preferences import Preferences

FIXTURES = Path(__file__).parents[2] / "fixtures/feeds/jobicy"
NOW = datetime(2026, 11, 19, 12, tzinfo=UTC)
PREFS = Preferences(titles=["Business Analyst"], locations=["Austin, TX", "Remote"])
LAST_PAGE = {"success": True, "jobCount": 0, "jobs": [], "nextCursor": None, "hasMore": False}


def page(name: str) -> dict[str, Any]:
    found: dict[str, Any] = json.loads((FIXTURES / f"{name}.json").read_text())
    return found


async def no_sleep(seconds: float) -> None:
    pass


@pytest.fixture
async def http(settings: Settings) -> AsyncIterator[httpx.AsyncClient]:
    async with create_http_client(settings, sleep=no_sleep) as client:
        yield client


def everything(settings: Settings) -> Settings:
    return settings.model_copy(update={"feed_first_run_days": 365})


def mock_pages(respx_mock: respx.MockRouter) -> list[httpx.Request]:
    """The two fixture pages, then an empty last one, by the cursor each request sends."""
    first, second = page("page1"), page("page2")
    by_cursor = {None: first, first["nextCursor"]: second, second["nextCursor"]: LAST_PAGE}
    asked: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        asked.append(request)
        return httpx.Response(200, json=by_cursor[request.url.params.get("cursor")])

    respx_mock.get(url__startswith=API).mock(side_effect=answer)
    return asked


def consultant(*locations: str) -> Preferences:
    return Preferences(titles=["Consultant"], locations=list(locations))


def test_jobicy_is_registered() -> None:
    assert FEEDS["jobicy"] is JOBICY
    assert not JOBICY.internships


def test_jobicy_query_from_preferences() -> None:
    wanted = Preferences(
        titles=[
            "Business Analyst",
            "business analyst",
            "Implementation Consultant",
            "QA",
            "Associate Business Systems Analyst for Enterprise Resource Planning",
        ],
        locations=["Remote", "Austin, TX", "New York, NY, United States"],
    )

    assert queries(wanted) == [
        {"count": "100", "tag": "Business Analyst", "geo": "usa"},
        {"count": "100", "tag": "Implementation Consultant", "geo": "usa"},
        # The API takes at most 50 characters; too short a title is left out.
        {"count": "100", "tag": "Associate Business Systems Analyst for Enterprise", "geo": "usa"},
    ]
    # Locations in two countries, or none, leave the search worldwide.
    worldwide = [{"count": "100", "tag": "Consultant"}]
    assert queries(consultant("Toronto, Canada", "Austin, TX")) == worldwide
    assert queries(consultant("Remote")) == worldwide
    assert queries(consultant("London, UK"))[0]["geo"] == "uk"


async def test_jobicy_parses_fixture(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    asked = mock_pages(respx_mock)

    fetched = await JOBICY.fetch(http, everything(settings), PREFS, cursor={}, now=NOW)

    assert dict(asked[0].url.params) == {
        "count": "100",
        "tag": "Business Analyst",
        "geo": "usa",
    }
    assert len(asked) == 3
    by_id = {p.external_id: p for p in fetched.postings}
    assert len(by_id) == 8
    risk = by_id["jobicy:155772"]
    link = "https://jobicy.com/jobs/155772-risk-analyst"
    assert risk.company_name == "Flex"
    assert risk.title == "Risk Analyst"
    assert risk.location == "USA"
    assert risk.workplace is Workplace.REMOTE
    assert risk.posted_at == datetime(2026, 11, 18, 4, 15, 27, tzinfo=UTC)
    assert risk.source is JobSource.AGGREGATOR
    # The API gives only Jobicy's own page, which Teky never opens.
    assert risk.apply_url == link
    assert aggregator_link(risk.apply_url)
    assert risk.raw == {"via": "feed", "feed": "jobicy", "link": link}
    assert risk.description
    assert "<p>" not in risk.description
    assert by_id["jobicy:153371"].location == "Hong Kong; Singapore; USA"
    newest = int(datetime(2026, 11, 18, 14, 50, 18, tzinfo=UTC).timestamp())
    assert list(fetched.cursor["seen_through"].values()) == [newest]


async def test_jobicy_stops_paging_a_day_past_its_last_read(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    asked = mock_pages(respx_mock)
    first = await JOBICY.fetch(http, everything(settings), PREFS, cursor={}, now=NOW)
    asked.clear()

    fetched = await JOBICY.fetch(http, everything(settings), PREFS, cursor=first.cursor, now=NOW)

    # The second page reaches past a day before the newest job last read, so no third is asked.
    assert len(asked) == 2
    ids = {p.external_id for p in fetched.postings}
    assert "jobicy:162995" in ids
    assert "jobicy:162962" not in ids
    assert fetched.cursor == first.cursor


async def test_jobicy_error_answer_fails_the_read(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    respx_mock.get(url__startswith=API).respond(429, json={"success": False, "error": "slow"})

    with pytest.raises(httpx.HTTPStatusError):
        await JOBICY.fetch(http, settings, PREFS, cursor={}, now=NOW)
