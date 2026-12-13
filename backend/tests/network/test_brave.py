from datetime import UTC, datetime

import httpx
import pytest
import respx
import structlog.testing

from teky.config import Settings
from teky.network.brave import BRAVE_URL, SearchDeferred, brave_budget, web_results
from tests.fakes import FakeRedis, a_budget

MONDAY = datetime(2026, 12, 7, 12, tzinfo=UTC)


async def test_budget_refuses_searches_past_the_days_limit() -> None:
    redis = FakeRedis()
    budget = a_budget(per_day=2, redis=redis, now=MONDAY)

    assert [await budget.take("day") for _ in range(3)] == [True, True, False]
    assert await budget.remaining() == 0
    # A new UTC date starts again at zero.
    tomorrow = a_budget(per_day=2, redis=redis, now=datetime(2026, 12, 8, 0, 1, tzinfo=UTC))
    assert await tomorrow.remaining() == 2
    assert await tomorrow.take("day") is True
    assert redis.expires["teky:brave:day:2026-12-08"] == 2 * 24 * 3600


async def test_the_days_limit_leaves_room_for_the_weekly_board_search(settings: Settings) -> None:
    copy = settings.model_copy(
        update={"brave_searches_per_day": 30, "board_search_queries_per_week": 35}
    )
    budget = brave_budget(FakeRedis(), copy)

    assert budget is not None
    assert (budget.per_day, budget.per_week) == (25, 35)
    assert brave_budget(None, copy) is None


async def test_a_day_with_no_share_left_is_logged(settings: Settings) -> None:
    copy = settings.model_copy(
        update={"brave_searches_per_day": 5, "board_search_queries_per_week": 60}
    )
    with structlog.testing.capture_logs() as logs:
        budget = brave_budget(FakeRedis(), copy)

    assert budget is not None
    assert budget.per_day == 0
    assert any(e["event"] == "brave.no_daily_searches" for e in logs)


async def test_a_402_spends_the_rest_of_the_day(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    redis = FakeRedis()
    budget = a_budget(per_day=10, per_week=10, redis=redis, now=MONDAY)
    route = respx_mock.get(BRAVE_URL).respond(402)

    with pytest.raises(SearchDeferred):
        await web_results(http, "key", "q", budget=budget)

    assert await budget.remaining() == 0
    assert await budget.take("week") is False
    with pytest.raises(SearchDeferred):
        await web_results(http, "key", "q", budget=budget)
    assert route.call_count == 1


async def test_board_search_draws_on_the_weekly_budget(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    budget = a_budget(per_day=1, per_week=2, now=MONDAY)
    route = respx_mock.get(BRAVE_URL).respond(200, json={"web": {"results": [{"url": "u"}]}})

    for _ in range(2):
        assert await web_results(http, "key", "q", budget=budget, kind="week") == [{"url": "u"}]
    with pytest.raises(SearchDeferred):
        await web_results(http, "key", "q", budget=budget, kind="week")

    assert route.call_count == 2
    # The day's share was not touched.
    assert await budget.remaining() == 1


async def test_a_refused_search_sends_nothing(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    route = respx_mock.get(BRAVE_URL).respond(200, json={})

    with pytest.raises(SearchDeferred):
        await web_results(http, "key", "q", budget=a_budget(per_day=0))
    with pytest.raises(SearchDeferred):
        await web_results(http, "key", "q", budget=None)

    assert not route.called


@pytest.mark.parametrize("status", [429, 500, 503])
async def test_a_busy_or_failing_api_defers_the_search(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter, status: int
) -> None:
    respx_mock.get(BRAVE_URL).respond(status)
    budget = a_budget(per_day=10, now=MONDAY)

    with pytest.raises(SearchDeferred):
        await web_results(http, "key", "q", budget=budget)

    # Only a 402 means the quota is gone.
    assert await budget.remaining() == 9


async def test_a_transport_error_defers_the_search(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    respx_mock.get(BRAVE_URL).mock(side_effect=httpx.ConnectError("down"))

    with pytest.raises(SearchDeferred):
        await web_results(http, "key", "q", budget=a_budget())


async def test_another_client_error_is_raised_as_it_was(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    respx_mock.get(BRAVE_URL).respond(401)

    with pytest.raises(httpx.HTTPStatusError):
        await web_results(http, "key", "q", budget=a_budget())
