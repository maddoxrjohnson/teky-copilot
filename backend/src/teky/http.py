import asyncio
import random
import time
from collections import defaultdict
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime

import httpx
import structlog

from teky.config import Settings, get_settings

log = structlog.get_logger()

# Job data from these platforms only ever reaches Teky through the user's alert emails. Their
# terms forbid automated access, so nothing here may contact them, tracking redirects included.
BLOCKED_DOMAINS = frozenset(
    {
        "linkedin.com",
        "linkedin.cn",
        "lnkd.in",
        "licdn.com",
        "joinhandshake.com",
        "joinhandshake.co.uk",
        "hiring.cafe",
        "hiringcafe.com",
    }
)
# Indeed runs a site under most country codes (indeed.es, indeed.co.jp, indeed.com.br, ...).
_BLOCKED_IN_ANY_COUNTRY = frozenset({"indeed"})
RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})
MAX_RETRY_AFTER = 60.0

Sleep = Callable[[float], Awaitable[None]]


class BlockedHostError(Exception):
    def __init__(self, host: str) -> None:
        super().__init__(f"refusing to contact {host}: Teky never talks to that platform")
        self.host = host


def is_blocked_host(host: str) -> bool:
    host = host.lower().rstrip(".")
    if any(host == domain or host.endswith(f".{domain}") for domain in BLOCKED_DOMAINS):
        return True
    labels = host.split(".")
    return any(
        label in _BLOCKED_IN_ANY_COUNTRY and _is_country_suffix(labels[i + 1 :])
        for i, label in enumerate(labels)
    )


def _is_country_suffix(labels: list[str]) -> bool:
    return 1 <= len(labels) <= 2 and all(1 <= len(label) <= 3 for label in labels)


class HostRateLimiter:
    def __init__(
        self,
        rate: float,
        burst: int = 1,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Sleep = asyncio.sleep,
    ) -> None:
        self.rate = rate
        self.burst = max(burst, 1)
        self._clock = clock
        self._sleep = sleep
        self._buckets: dict[str, tuple[float, float]] = {}
        self._locks: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)

    async def acquire(self, host: str) -> None:
        async with self._locks[host]:
            now = self._clock()
            tokens, stamp = self._buckets.get(host, (float(self.burst), now))
            # Elapsed can be negative while earlier callers' waits are still in the future.
            tokens = min(float(self.burst), tokens + (now - stamp) * self.rate)
            stamp = now
            if tokens < 1:
                wait = (1 - tokens) / self.rate
                await self._sleep(wait)
                tokens, stamp = 1.0, now + wait
            self._buckets[host] = (tokens - 1, stamp)


def retry_after_seconds(response: httpx.Response) -> float | None:
    value = response.headers.get("retry-after")
    if not value:
        return None
    try:
        seconds = float(value)
    except ValueError:
        try:
            seconds = (parsedate_to_datetime(value) - datetime.now(UTC)).total_seconds()
        except (TypeError, ValueError):
            return None
    return min(max(seconds, 0.0), MAX_RETRY_AFTER)


class PoliteTransport(httpx.AsyncBaseTransport):
    def __init__(
        self,
        inner: httpx.AsyncBaseTransport,
        limiter: HostRateLimiter,
        *,
        max_retries: int,
        backoff: float = 0.5,
        sleep: Sleep = asyncio.sleep,
    ) -> None:
        self.inner = inner
        self.limiter = limiter
        self.max_retries = max_retries
        self.backoff = backoff
        self._sleep = sleep

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        # Checked here rather than on the client so redirects are caught too.
        host = request.url.host
        if is_blocked_host(host):
            raise BlockedHostError(host)

        for attempt in range(self.max_retries + 1):
            last = attempt == self.max_retries
            await self.limiter.acquire(host)
            try:
                response = await self.inner.handle_async_request(request)
            except (httpx.TimeoutException, httpx.NetworkError) as exc:
                if last:
                    raise
                delay = self._backoff(attempt)
                log.info("http.retry", host=host, error=type(exc).__name__, delay=delay)
            else:
                if response.status_code not in RETRY_STATUSES or last:
                    return response
                delay = self._retry_delay(response, attempt)
                await response.aclose()
                log.info("http.retry", host=host, status=response.status_code, delay=delay)
            await self._sleep(delay)
        raise AssertionError("unreachable")

    def _backoff(self, attempt: int) -> float:
        return self.backoff * 2.0**attempt * random.uniform(0.8, 1.2)

    def _retry_delay(self, response: httpx.Response, attempt: int) -> float:
        delay = retry_after_seconds(response)
        return self._backoff(attempt) if delay is None else delay

    async def aclose(self) -> None:
        await self.inner.aclose()


def create_http_client(
    settings: Settings | None = None,
    *,
    limiter: HostRateLimiter | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    sleep: Sleep = asyncio.sleep,
) -> httpx.AsyncClient:
    settings = settings or get_settings()
    limiter = limiter or HostRateLimiter(
        settings.http_requests_per_second, settings.http_burst, sleep=sleep
    )
    polite = PoliteTransport(
        transport or httpx.AsyncHTTPTransport(),
        limiter,
        max_retries=settings.http_max_retries,
        sleep=sleep,
    )
    return httpx.AsyncClient(
        transport=polite,
        timeout=httpx.Timeout(settings.http_timeout, connect=10.0),
        headers={"User-Agent": settings.http_user_agent},
        follow_redirects=True,
        max_redirects=5,
    )
