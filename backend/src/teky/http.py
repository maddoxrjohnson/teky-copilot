import asyncio
import ipaddress
import random
import socket
import time
from collections import defaultdict
from collections.abc import Awaitable, Callable, Iterable
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime

import httpcore
import httpx
import structlog

from teky.config import Settings, get_settings
from teky.observability.metrics import BLOCKED_HOSTS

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
BLOCKED_IN_ANY_COUNTRY = frozenset({"indeed"})
RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})
MAX_RETRY_AFTER = 60.0

Sleep = Callable[[float], Awaitable[None]]


class RefusedHost(Exception):
    def __init__(self, host: str, why: str) -> None:
        super().__init__(f"refusing to contact {host}: {why}")
        self.host = host


class BlockedHostError(RefusedHost):
    def __init__(self, host: str) -> None:
        super().__init__(host, "Teky never talks to that platform")


class PrivateAddressError(RefusedHost):
    def __init__(self, host: str, address: str) -> None:
        super().__init__(host, f"{address} is not a public address")
        self.address = address


class OfflineError(RefusedHost):
    def __init__(self, host: str) -> None:
        super().__init__(host, "demo mode makes no requests")


class UnresolvableHost(httpcore.ConnectError):
    pass


class OfflineTransport(httpx.AsyncBaseTransport):
    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        raise OfflineError(request.url.host)


def is_blocked_host(host: str) -> bool:
    host = host.lower().rstrip(".")
    if any(host == domain or host.endswith(f".{domain}") for domain in BLOCKED_DOMAINS):
        return True
    labels = host.split(".")
    return any(
        label in BLOCKED_IN_ANY_COUNTRY and _is_country_suffix(labels[i + 1 :])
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


Resolve = Callable[[str, int], Awaitable[list[str]]]


async def resolve(host: str, port: int) -> list[str]:
    infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return [str(info[4][0]) for info in infos]


def is_public_address(address: str) -> bool:
    ip = ipaddress.ip_address(address.split("%", 1)[0])
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip.is_global and not ip.is_multicast


class PublicOnlyBackend(httpcore.AsyncNetworkBackend):
    """Refuses connections that would reach this machine or its network instead of the internet.

    Teky fetches URLs it scraped from emails and web pages, and a hostile page could point it at
    the local Postgres, a router or a cloud metadata endpoint. The name is resolved here, at
    connect time, and the socket goes to the very address that was checked, so a name that
    answers with a public address for a check and a private one a moment later gets nowhere.
    TLS still verifies the certificate against the name, since httpcore sends it as the SNI.
    """

    def __init__(
        self,
        *,
        allowed_hosts: frozenset[str] = frozenset(),
        resolver: Resolve | None = None,
        inner: httpcore.AsyncNetworkBackend | None = None,
    ) -> None:
        self.allowed_hosts = allowed_hosts
        self._resolver = resolver
        self.inner = inner or httpcore.AnyIOBackend()

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,  # noqa: ASYNC109 (httpcore names it)
        local_address: str | None = None,
        socket_options: Iterable[httpcore.SOCKET_OPTION] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        name = host.lower().rstrip(".")
        addresses = [host] if name in self.allowed_hosts else await self._public(name, port)
        error: OSError | httpcore.ConnectError | httpcore.ConnectTimeout | None = None
        for address in addresses:
            try:
                return await self.inner.connect_tcp(
                    address,
                    port,
                    timeout=timeout,
                    local_address=local_address,
                    socket_options=socket_options,
                )
            except (OSError, httpcore.ConnectError, httpcore.ConnectTimeout) as exc:
                error = exc
        assert error is not None
        raise error

    async def _public(self, host: str, port: int) -> list[str]:
        try:
            addresses = [str(ipaddress.ip_address(host.strip("[]")))]
        except ValueError:
            try:
                addresses = await (self._resolver or resolve)(host, port)
            # A label over 63 characters fails to encode before any lookup is made.
            except (OSError, UnicodeError) as exc:
                raise UnresolvableHost(f"can't resolve {host}: {exc}") from exc
        for address in addresses:
            if not is_public_address(address):
                raise PrivateAddressError(host, address)
        return addresses

    async def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,  # noqa: ASYNC109 (httpcore names it)
        socket_options: Iterable[httpcore.SOCKET_OPTION] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        raise PrivateAddressError(path, "a unix socket")

    async def sleep(self, seconds: float) -> None:
        await self.inner.sleep(seconds)


class PublicOnlyTransport(httpx.AsyncHTTPTransport):
    def __init__(self, backend: PublicOnlyBackend) -> None:
        super().__init__()
        # httpx has no public hook for the network backend, so the pool is rebuilt with httpx's
        # own defaults around it.
        self._pool = httpcore.AsyncConnectionPool(
            ssl_context=httpx.create_ssl_context(),
            max_connections=100,
            max_keepalive_connections=20,
            keepalive_expiry=5.0,
            network_backend=backend,
        )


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
            BLOCKED_HOSTS.labels("http").inc()
            raise BlockedHostError(host)

        for attempt in range(self.max_retries + 1):
            last = attempt == self.max_retries
            await self.limiter.acquire(host)
            try:
                response = await self.inner.handle_async_request(request)
            except (httpx.TimeoutException, httpx.NetworkError) as exc:
                # A name that doesn't exist won't by the next attempt either.
                if last or isinstance(exc.__cause__, UnresolvableHost):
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
    if settings.demo:
        transport = OfflineTransport()
    # A test's mock transport never opens a socket, so only the real one needs the check.
    network = transport or PublicOnlyTransport(
        PublicOnlyBackend(
            allowed_hosts=frozenset(h.lower() for h in settings.http_allowed_private_hosts)
        )
    )
    polite = PoliteTransport(
        network,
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
