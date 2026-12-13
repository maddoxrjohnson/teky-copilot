import math
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

import httpx
import structlog
from redis.exceptions import RedisError

from teky.config import Settings

log = structlog.get_logger()

BRAVE_URL = "https://api.search.brave.com/res/v1/web/search"
# "day" is for ATS linking and contacts; "week" is for the weekly board search.
type Kind = Literal["day", "week"]
_DAY_KEY_TTL = timedelta(days=2)
_WEEK_KEY_TTL = timedelta(days=9)


class SearchDeferred(Exception):
    """A web search was not made, or failed in a way that says nothing about the query: refused
    by the budget, or a 402, 429, 5xx or transport error. To try again later, not to record."""


class BraveBudget:
    """Counts a copy's Brave searches in Redis, per UTC day and per ISO week. The key's monthly
    quota is shared by every copy, so each copy's share is set by its own env."""

    def __init__(
        self,
        redis: Any,
        *,
        per_day: int,
        per_week: int,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.redis = redis
        self.per_day = per_day
        self.per_week = per_week
        self._now = now

    def _slot(self, kind: Kind) -> tuple[str, int, timedelta]:
        today = self._now().astimezone(UTC).date()
        if kind == "day":
            return f"teky:brave:day:{today.isoformat()}", self.per_day, _DAY_KEY_TTL
        year, week, _ = today.isocalendar()
        return f"teky:brave:week:{year}-W{week:02d}", self.per_week, _WEEK_KEY_TTL

    async def take(self, kind: Kind) -> bool:
        """Counts one search before it is sent. False once the limit is passed, or when the
        count can't be kept: no search goes out unless it was counted."""
        key, limit, ttl = self._slot(kind)
        try:
            count = await self.redis.incr(key)
            if count == 1:
                await self.redis.expire(key, int(ttl.total_seconds()))
        except RedisError as exc:
            log.warning("brave.budget_unavailable", error=str(exc))
            return False
        return bool(count <= limit)

    async def remaining(self) -> int:
        """Searches left today for linking and contacts."""
        key, limit, _ = self._slot("day")
        try:
            used = int(await self.redis.get(key) or 0)
        except RedisError as exc:
            log.warning("brave.budget_unavailable", error=str(exc))
            return 0
        return max(limit - used, 0)

    async def spend_all(self) -> None:
        """For a 402: the shared key's quota is gone, so nothing more is sent today or this week."""
        for kind in ("day", "week"):
            key, limit, ttl = self._slot(kind)
            try:
                await self.redis.set(key, limit, ex=int(ttl.total_seconds()))
            except RedisError as exc:
                log.warning("brave.budget_unavailable", error=str(exc))


def brave_budget(redis: Any, settings: Settings) -> BraveBudget | None:
    """The copy's budget, or None without Redis, which sends no searches. The weekly board
    search is spread over the days, so the day's limit leaves room for it."""
    if redis is None:
        return None
    weekly_share = math.ceil(settings.board_search_queries_per_week / 7)
    per_day = max(settings.brave_searches_per_day - weekly_share, 0)
    if per_day == 0:
        log.warning(
            "brave.no_daily_searches",
            per_day=settings.brave_searches_per_day,
            per_week=settings.board_search_queries_per_week,
        )
    return BraveBudget(redis, per_day=per_day, per_week=settings.board_search_queries_per_week)


async def web_results(
    http: httpx.AsyncClient,
    api_key: str,
    query: str,
    *,
    budget: BraveBudget | None,
    kind: Kind = "day",
) -> list[dict[str, Any]]:
    if budget is None or not await budget.take(kind):
        raise SearchDeferred(query)
    try:
        response = await http.get(
            BRAVE_URL,
            params={"q": query, "count": 10},
            headers={"Accept": "application/json", "X-Subscription-Token": api_key},
        )
        response.raise_for_status()
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        if status == 402:
            await budget.spend_all()
        if status in (402, 429) or status >= 500:
            raise SearchDeferred(f"HTTP {status}") from exc
        raise
    except httpx.TransportError as exc:
        raise SearchDeferred(str(exc)) from exc
    results: list[dict[str, Any]] = response.json().get("web", {}).get("results", [])
    return results
