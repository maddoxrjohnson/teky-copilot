import asyncio
import fcntl
import ipaddress
import json
import os
import random
import socket
import threading
import time
import weakref
from collections import defaultdict
from collections.abc import Awaitable, Callable, Iterable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from http import HTTPStatus
from math import isfinite
from pathlib import Path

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
WORKDAY_DOMAINS = frozenset({"myworkdayjobs.com", "myworkdaysite.com", "myworkday.com"})
# A 429 from Workday stops all Workday traffic for the longer of its Retry-After (honoured up to
# 24 h) and base * 2**strikes, which the ceiling caps. Once the strikes reach MAX_STRIKES it waits
# a full day: asking every 30 min kept getting 429s.
WORKDAY_COOLDOWN_BASE = 60.0
WORKDAY_COOLDOWN_CEILING = 1800.0
MAX_HONOURED_RETRY_AFTER = 86400.0
# The first strike count whose backoff reaches the ceiling; at this count the cooldown is a day.
MAX_STRIKES = 5
WORKDAY_COOLDOWN_AT_MAX_STRIKES = 86400.0
# Slots reserved further out than this are a sign of a bad file, not a real queue.
MAX_PACE_BACKLOG = 600.0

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


class RateLimited(RefusedHost):
    def __init__(self, host: str, until: float) -> None:
        stamp = datetime.fromtimestamp(until, UTC).isoformat(timespec="seconds")
        super().__init__(host, f"it asked Teky to slow down until {stamp}")
        self.until = until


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


def is_workday_host(host: str) -> bool:
    host = host.lower().rstrip(".")
    return any(host == domain or host.endswith(f".{domain}") for domain in WORKDAY_DOMAINS)


def is_rate_limit(exc: BaseException) -> bool:
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code == HTTPStatus.TOO_MANY_REQUESTS
    return isinstance(exc, RateLimited)


def is_workday_rate_limit(exc: BaseException) -> bool:
    if isinstance(exc, httpx.HTTPStatusError):
        return is_rate_limit(exc) and is_workday_host(exc.request.url.host)
    return isinstance(exc, RateLimited)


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


def raw_retry_after(response: httpx.Response) -> float | None:
    value = response.headers.get("retry-after")
    if not value:
        return None
    try:
        seconds = float(value)
        if not isfinite(seconds):
            return None
    except ValueError:
        try:
            seconds = (parsedate_to_datetime(value) - datetime.now(UTC)).total_seconds()
        except (TypeError, ValueError):
            return None
    return max(seconds, 0.0)


def retry_after_seconds(response: httpx.Response) -> float | None:
    seconds = raw_retry_after(response)
    return None if seconds is None else min(seconds, MAX_RETRY_AFTER)


class WorkdayPacer:
    """One pace for every Workday host, since each tenant is its own host but they share our IP.

    The state is a small JSON file when a path is given, so the API, the worker and both stacks
    on the server all line up behind the same slot and the same cooldown. Without a file, or if
    it can't be used, the same logic runs in this process alone. The file is only ever a hint:
    a missing, unreadable or damaged one counts as empty and never stops a request.
    """

    def __init__(
        self,
        interval: float,
        *,
        path: Path | None = None,
        clock: Callable[[], float] = time.time,
        sleep: Sleep = asyncio.sleep,
    ) -> None:
        self.interval = interval
        self.path = path
        self._clock = clock
        self._sleep = sleep
        self._memory: dict[str, float] = {}
        self._guard = threading.Lock()
        self._unlockable_logged = False

    async def wait_turn(self, host: str) -> None:
        wait = await asyncio.to_thread(self._reserve, host)
        if wait > 0:
            await self._sleep(wait)
            # A 429 may have come in while this request waited for its slot.
            await asyncio.to_thread(self._refuse_in_cooldown, host)

    async def rate_limited(self, host: str, retry_after: float | None) -> None:
        await asyncio.to_thread(self._start_cooldown, host, retry_after)

    async def succeeded(self) -> None:
        await asyncio.to_thread(self._clear_strikes)

    def accepting(self) -> bool:
        """Whether the shared cooldown from the last 429 is over. Reserves no slot."""
        with self._locked() as state:
            return state["cooldown_until"] <= self._clock()

    async def wait_out_short_cooldown(
        self, *, max_wait: float = 120.0, max_strikes: int = 2
    ) -> bool:
        """Sleeps until a short cooldown is over and says whether requests may go again. A long
        one, or one after more strikes, is left for a later run. Reserves no slot."""
        remaining, strikes = await asyncio.to_thread(self._cooldown_left)
        if remaining <= 0:
            return True
        if remaining > max_wait or strikes > max_strikes:
            return False
        await self._sleep(remaining)
        return True

    def _cooldown_left(self) -> tuple[float, int]:
        with self._locked() as state:
            return state["cooldown_until"] - self._clock(), int(state["strikes"])

    def _reserve(self, host: str) -> float:
        with self._locked() as state:
            now = self._clock()
            self._raise_in_cooldown(state, host, now)
            slot = max(now, state["next_at"])
            state["next_at"] = slot + self.interval
            return slot - now

    def _refuse_in_cooldown(self, host: str) -> None:
        with self._locked() as state:
            self._raise_in_cooldown(state, host, self._clock())

    @staticmethod
    def _raise_in_cooldown(state: dict[str, float], host: str, now: float) -> None:
        if state["cooldown_until"] > now:
            raise RateLimited(host, state["cooldown_until"])

    def _start_cooldown(self, host: str, retry_after: float | None) -> None:
        with self._locked() as state:
            strikes = int(state["strikes"])
            computed = (
                WORKDAY_COOLDOWN_AT_MAX_STRIKES
                if strikes >= MAX_STRIKES
                else min(WORKDAY_COOLDOWN_BASE * 2.0**strikes, WORKDAY_COOLDOWN_CEILING)
            )
            cooldown = max(min(retry_after or 0.0, MAX_HONOURED_RETRY_AFTER), computed)
            state["cooldown_until"] = max(state["cooldown_until"], self._clock() + cooldown)
            state["strikes"] = strikes + 1
        log.warning(
            "http.workday_rate_limited",
            host=host,
            retry_after=retry_after,
            cooldown=cooldown,
            strikes=strikes + 1,
        )

    def _clear_strikes(self) -> None:
        with self._locked() as state:
            state["strikes"] = 0.0

    @contextmanager
    def _locked(self) -> Iterator[dict[str, float]]:
        """The state, under a lock other processes on the same file respect too."""
        with self._guard:
            fd = self._open()
            try:
                if fd is not None:
                    try:
                        fcntl.flock(fd, fcntl.LOCK_EX)
                    except OSError:
                        # Some volumes can't lock; pace within this process instead.
                        if not self._unlockable_logged:
                            self._unlockable_logged = True
                            log.warning("http.workday_pace_unlockable", path=str(self.path))
                        os.close(fd)
                        fd = None
                state, stored = self._read(fd)
                try:
                    yield state
                finally:
                    # Also when a refusal raised, so a capped cooldown is saved and can run out.
                    if state != stored:
                        self._write(fd, state)
            finally:
                if fd is not None:
                    os.close(fd)

    def _open(self) -> int | None:
        if self.path is None:
            return None
        try:
            return os.open(self.path, os.O_RDWR | os.O_CREAT, 0o644)
        except OSError:
            return None

    def _read(self, fd: int | None) -> tuple[dict[str, float], dict[str, float]]:
        """The state with its caps applied, and the values as stored, to tell if it needs saving."""
        raw: object = self._memory
        if fd is not None:
            try:
                os.lseek(fd, 0, os.SEEK_SET)
                raw = json.loads(os.read(fd, 65536) or b"{}")
            except (OSError, ValueError):
                raw = {}
        found = raw if isinstance(raw, dict) else {}
        stored = {key: 0.0 for key in ("next_at", "cooldown_until", "strikes")}
        for key in stored:
            value = found.get(key)
            if isinstance(value, int):
                # Too big for a float; any cap below is far smaller.
                value = max(min(value, 10**18), -(10**18))
            if isinstance(value, int | float) and not isinstance(value, bool) and isfinite(value):
                stored[key] = float(value)
        state = dict(stored)
        state["strikes"] = min(max(state["strikes"], 0.0), float(MAX_STRIKES))
        # A clock jump or a bad write must not leave Workday shut out for good.
        now = self._clock()
        state["cooldown_until"] = min(state["cooldown_until"], now + MAX_HONOURED_RETRY_AFTER)
        state["next_at"] = min(state["next_at"], now + MAX_PACE_BACKLOG)
        return state, stored

    def _write(self, fd: int | None, state: dict[str, float]) -> None:
        if fd is None:
            self._memory = state
            return
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            os.ftruncate(fd, 0)
            os.write(fd, json.dumps(state).encode())
        except OSError:
            log.warning("http.workday_pace_unwritable", path=str(self.path))


Resolve = Callable[[str, int], Awaitable[list[str]]]


async def resolve(host: str, port: int) -> list[str]:
    infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return [str(info[4][0]) for info in infos]


# IPv6 ranges whose last 32 bits are an IPv4 address the packet ends up at; Python calls
# NAT64 and IPv4-compatible addresses global whatever they carry.
_CARRIES_IPV4 = tuple(
    ipaddress.IPv6Network(n) for n in ("::/96", "::ffff:0:0/96", "::ffff:0:0:0/96", "64:ff9b::/96")
)
_GLOBAL_UNICAST = ipaddress.IPv6Network("2000::/3")


def is_public_address(address: str) -> bool:
    ip: ipaddress.IPv4Address | ipaddress.IPv6Address = ipaddress.ip_address(
        address.split("%", 1)[0]
    )
    if isinstance(ip, ipaddress.IPv6Address):
        if any(ip in net for net in _CARRIES_IPV4):
            ip = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
        elif ip not in _GLOBAL_UNICAST:
            return False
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
        pacer: WorkdayPacer | None = None,
        backoff: float = 0.5,
        sleep: Sleep = asyncio.sleep,
    ) -> None:
        self.inner = inner
        self.limiter = limiter
        self.pacer = pacer
        self.max_retries = max_retries
        self.backoff = backoff
        self._sleep = sleep

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        # Checked here rather than on the client so redirects are caught too.
        host = request.url.host
        if is_blocked_host(host):
            BLOCKED_HOSTS.labels("http").inc()
            raise BlockedHostError(host)

        pacer = self.pacer if is_workday_host(host) else None
        for attempt in range(self.max_retries + 1):
            last = attempt == self.max_retries
            if pacer is not None:
                await pacer.wait_turn(host)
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
                if pacer is not None:
                    if response.status_code == 429:
                        # Asking again soon is what got us here; the cooldown covers every caller.
                        await pacer.rate_limited(host, raw_retry_after(response))
                        return response
                    if response.is_success:
                        await pacer.succeeded()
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
    pacer: WorkdayPacer | None = None,
    sleep: Sleep = asyncio.sleep,
) -> httpx.AsyncClient:
    settings = settings or get_settings()
    pacer = pacer or WorkdayPacer(
        settings.workday_min_interval_seconds, path=settings.workday_pace_file, sleep=sleep
    )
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
        pacer=pacer,
        sleep=sleep,
    )
    client = httpx.AsyncClient(
        transport=polite,
        timeout=httpx.Timeout(settings.http_timeout, connect=10.0),
        headers={"User-Agent": settings.http_user_agent},
        follow_redirects=True,
        max_redirects=5,
    )
    _pacers[client] = pacer
    return client


# httpx has no public way back from a client to its transport.
_pacers: weakref.WeakKeyDictionary[httpx.AsyncClient, WorkdayPacer] = weakref.WeakKeyDictionary()


def pacer_of(client: httpx.AsyncClient) -> WorkdayPacer | None:
    return _pacers.get(client)
