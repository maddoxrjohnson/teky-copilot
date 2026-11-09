import httpx
import pytest
import respx

from teky.config import Settings
from teky.http import (
    BlockedHostError,
    HostRateLimiter,
    PublicOnlyBackend,
    PublicOnlyTransport,
    create_http_client,
    is_blocked_host,
)


@pytest.mark.parametrize(
    "url",
    [
        "https://www.linkedin.com/jobs/view/4012345678",
        "https://linkedin.com/comm/jobs/view/1",
        "https://LinkedIn.COM./company/acme",
        "https://lnkd.in/gAbCdE",
        "https://app.joinhandshake.com/stu/jobs/9",
        "https://click.joinhandshake.com/ls/click?upn=x",
        "https://hiring.cafe/viewjob/abc",
        "https://www.indeed.com/viewjob?jk=1a2b3c",
        "https://engage.indeed.com/f/a/xyz",
        "https://uk.indeed.com/viewjob?jk=1",
        "https://www.indeed.co.uk/viewjob?jk=1",
        "https://es.indeed.es/ver-oferta?jk=1",
        "https://jp.indeed.co.jp/viewjob?jk=1",
        "https://www.indeed.com.br/viewjob?jk=1",
        "https://www.joinhandshake.co.uk/jobs/9",
        "https://hiringcafe.com/viewjob/abc",
        "https://media.licdn.com/dms/image/x",
    ],
)
async def test_blocked_hosts_are_never_contacted(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter, url: str
) -> None:
    with pytest.raises(BlockedHostError):
        await http.get(url)
    assert not respx_mock.calls


@pytest.mark.parametrize(
    "host",
    [
        "boards.greenhouse.io",
        "api.lever.co",
        "notlinkedin.com",
        "indeed.company.com",
        "notindeed.com",
        "evil-hiringcafe.com",
    ],
)
def test_lookalike_hosts_are_allowed(host: str) -> None:
    assert not is_blocked_host(host)


async def test_redirects_into_a_blocked_host_are_refused(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    respx_mock.get("https://acme.example/careers").respond(
        302, headers={"Location": "https://www.linkedin.com/company/acme/jobs"}
    )
    with pytest.raises(BlockedHostError):
        await http.get("https://acme.example/careers")


async def test_sends_a_descriptive_user_agent(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    route = respx_mock.get("https://api.lever.co/v0/postings/acme").respond(200, json=[])
    await http.get("https://api.lever.co/v0/postings/acme")
    assert route.calls.last.request.headers["user-agent"] == settings.http_user_agent


async def test_retries_honor_retry_after(settings: Settings, respx_mock: respx.MockRouter) -> None:
    sleeps: list[float] = []

    async def sleep(seconds: float) -> None:
        sleeps.append(seconds)

    route = respx_mock.get("https://api.ashbyhq.com/x").mock(
        side_effect=[
            httpx.Response(429, headers={"Retry-After": "7"}),
            httpx.Response(503),
            httpx.Response(200, json={"ok": True}),
        ]
    )
    limiter = HostRateLimiter(1000.0, 100, sleep=sleep)
    async with create_http_client(settings, limiter=limiter, sleep=sleep) as http:
        response = await http.get("https://api.ashbyhq.com/x")

    assert response.status_code == 200
    assert route.call_count == 3
    assert sleeps[0] == 7
    assert 0 < sleeps[1] < 7


async def test_gives_up_after_max_retries(
    http: httpx.AsyncClient, settings: Settings, respx_mock: respx.MockRouter
) -> None:
    route = respx_mock.get("https://api.lever.co/down").respond(502)
    assert (await http.get("https://api.lever.co/down")).status_code == 502
    assert route.call_count == settings.http_max_retries + 1


async def test_client_errors_are_not_retried(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    route = respx_mock.get("https://api.lever.co/missing").respond(404)
    await http.get("https://api.lever.co/missing")
    assert route.call_count == 1


async def test_rate_limiter_spaces_requests_per_host() -> None:
    now = 0.0
    sleeps: list[float] = []

    async def sleep(seconds: float) -> None:
        sleeps.append(seconds)

    limiter = HostRateLimiter(2.0, 1, clock=lambda: now, sleep=sleep)
    for _ in range(3):
        await limiter.acquire("api.lever.co")
    await limiter.acquire("api.ashbyhq.com")
    assert sleeps == [0.5, 1.0]

    now = 10.0
    await limiter.acquire("api.lever.co")
    assert sleeps == [0.5, 1.0]


async def test_a_name_that_does_not_resolve_is_not_retried(settings: Settings) -> None:
    lookups: list[str] = []

    async def nowhere(host: str, port: int) -> list[str]:
        lookups.append(host)
        raise OSError("Name or service not known")

    async def no_sleep(seconds: float) -> None:
        pass

    transport = PublicOnlyTransport(PublicOnlyBackend(resolver=nowhere))
    async with create_http_client(settings, transport=transport, sleep=no_sleep) as http:
        with pytest.raises(httpx.ConnectError, match="can't resolve"):
            await http.get("https://careers.nowhere-labs.example/")
    assert lookups == ["careers.nowhere-labs.example"]


async def test_a_name_too_long_for_dns_does_not_resolve(settings: Settings) -> None:
    # A careers host guessed from a long company name can't be encoded at all.
    host = f"careers.{'a' * 70}.com"

    async def like_getaddrinfo(host: str, port: int) -> list[str]:
        host.encode("idna")
        raise AssertionError("encodable")

    transport = PublicOnlyTransport(PublicOnlyBackend(resolver=like_getaddrinfo))
    async with create_http_client(settings, transport=transport) as http:
        with pytest.raises(httpx.ConnectError, match="can't resolve"):
            await http.get(f"https://{host}/")
