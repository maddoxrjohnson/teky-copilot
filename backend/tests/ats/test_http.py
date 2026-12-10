import errno
import json
from math import isfinite
from pathlib import Path

import httpx
import pytest
import respx

from teky.config import Settings
from teky.http import (
    BlockedHostError,
    HostRateLimiter,
    PublicOnlyBackend,
    PublicOnlyTransport,
    RateLimited,
    WorkdayPacer,
    create_http_client,
    is_blocked_host,
    is_workday_host,
    pacer_of,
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


@pytest.mark.parametrize(
    ("host", "workday"),
    [
        ("acme.wd5.myworkdayjobs.com", True),
        ("wd3.myworkdaysite.com", True),
        ("acme.wd1.myworkday.com", True),
        ("ACME.WD5.MyWorkdayJobs.com.", True),
        ("myworkdayjobs.com.example", False),
        ("notmyworkday.com", False),
        ("api.lever.co", False),
    ],
)
def test_workday_hosts(host: str, workday: bool) -> None:
    assert is_workday_host(host) is workday


class Clock:
    def __init__(self, now: float = 1_000_000.0) -> None:
        self.now = now
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)


def workday_client(
    settings: Settings, clock: Clock, *, path: Path | None = None, interval: float = 3.0
) -> httpx.AsyncClient:
    pacer = WorkdayPacer(interval, path=path, clock=clock, sleep=clock.sleep)
    limiter = HostRateLimiter(1000.0, 100, sleep=clock.sleep)
    return create_http_client(settings, limiter=limiter, sleep=clock.sleep, pacer=pacer)


async def test_pacer_of_finds_the_pacer_create_http_client_was_given(
    settings: Settings,
) -> None:
    pacer = WorkdayPacer(3.0, path=None)
    async with create_http_client(settings, pacer=pacer) as http:
        assert pacer_of(http) is pacer
    async with httpx.AsyncClient() as bare:
        assert pacer_of(bare) is None


async def test_workday_tenants_share_one_pace(
    settings: Settings, respx_mock: respx.MockRouter
) -> None:
    clock = Clock()
    respx_mock.get(url__regex=r"https://\w+\.wd\d\.myworkdayjobs\.com/.*").respond(200)
    respx_mock.get("https://api.lever.co/v0/postings/acme").respond(200)

    async with workday_client(settings, clock) as http:
        await http.get("https://acme.wd5.myworkdayjobs.com/a")
        assert clock.sleeps == []
        await http.get("https://globex.wd1.myworkdayjobs.com/b")
        assert clock.sleeps == [3.0]
        await http.get("https://api.lever.co/v0/postings/acme")
        assert clock.sleeps == [3.0]


async def test_workday_429_starts_a_cooldown_without_retrying(
    settings: Settings, respx_mock: respx.MockRouter
) -> None:
    clock = Clock()
    start = clock.now
    url = "https://acme.wd5.myworkdayjobs.com/jobs"
    route = respx_mock.get(url).mock(
        side_effect=[
            httpx.Response(429, headers={"Retry-After": "120"}),
            httpx.Response(429),
            httpx.Response(429),
            httpx.Response(200),
            httpx.Response(429),
        ]
    )

    async with workday_client(settings, clock) as http:
        assert (await http.get(url)).status_code == 429
        assert route.call_count == 1
        clock.now = start + 119
        with pytest.raises(RateLimited) as refused:
            await http.get("https://globex.wd1.myworkdayjobs.com/other")
        assert refused.value.until == start + 120
        assert route.call_count == 1

        # Without a Retry-After each repeat backs off twice as long: 60 s, 120 s, 240 s.
        clock.now = start + 121
        assert (await http.get(url)).status_code == 429
        clock.now = start + 200
        with pytest.raises(RateLimited) as refused:
            await http.get(url)
        assert refused.value.until == start + 121 + 120

        clock.now = start + 1000
        assert (await http.get(url)).status_code == 429
        clock.now = start + 1001
        with pytest.raises(RateLimited) as refused:
            await http.get(url)
        assert refused.value.until == start + 1000 + 240

        # A good answer forgets the strikes.
        clock.now = start + 2000
        assert (await http.get(url)).status_code == 200
        assert (await http.get(url)).status_code == 429
        clock.now = start + 2001
        with pytest.raises(RateLimited) as refused:
            await http.get(url)
        assert refused.value.until == start + 2000 + 60


@pytest.mark.parametrize("value", ["nan", "inf", "-inf", "1e400"])
async def test_workday_non_finite_retry_after_falls_back_to_backoff(
    settings: Settings, respx_mock: respx.MockRouter, value: str
) -> None:
    clock = Clock()
    url = "https://acme.wd5.myworkdayjobs.com/jobs"
    respx_mock.get(url).respond(429, headers={"Retry-After": value})

    async with workday_client(settings, clock) as http:
        await http.get(url)
        with pytest.raises(RateLimited) as refused:
            await http.get(url)
    assert refused.value.until == clock.now + 60


async def test_non_finite_retry_after_is_ignored_off_workday(
    settings: Settings, respx_mock: respx.MockRouter
) -> None:
    clock = Clock()
    respx_mock.get("https://api.lever.co/x").mock(
        side_effect=[httpx.Response(429, headers={"Retry-After": "nan"}), httpx.Response(200)]
    )

    async with workday_client(settings, clock) as http:
        assert (await http.get("https://api.lever.co/x")).status_code == 200
    assert clock.sleeps
    assert all(isfinite(seconds) for seconds in clock.sleeps)


async def test_workday_explicit_retry_after_is_honoured_up_to_a_day(
    settings: Settings, respx_mock: respx.MockRouter
) -> None:
    clock = Clock()
    start = clock.now
    url = "https://acme.wd5.myworkdayjobs.com/jobs"
    respx_mock.get(url).mock(
        side_effect=[
            httpx.Response(429, headers={"Retry-After": "7200"}),
            httpx.Response(429, headers={"Retry-After": "999999"}),
        ]
    )

    async with workday_client(settings, clock) as http:
        await http.get(url)
        with pytest.raises(RateLimited) as refused:
            await http.get(url)
        assert refused.value.until == start + 7200

        # A later read must not cut the server's cooldown back to the computed ceiling.
        clock.now = start + 1
        with pytest.raises(RateLimited) as refused:
            await http.get(url)
        assert refused.value.until == start + 7200

        clock.now = start + 7201
        await http.get(url)
        with pytest.raises(RateLimited) as refused:
            await http.get(url)
    assert refused.value.until == start + 7201 + 86400


async def test_workday_429_at_max_strikes_cools_down_for_a_day(
    settings: Settings, respx_mock: respx.MockRouter, tmp_path: Path
) -> None:
    clock = Clock()
    start = clock.now
    path = tmp_path / "workday.json"
    path.write_text('{"strikes": 5}')
    url = "https://acme.wd5.myworkdayjobs.com/jobs"
    respx_mock.get(url).respond(429)

    async with workday_client(settings, clock, path=path) as http:
        assert (await http.get(url)).status_code == 429
        with pytest.raises(RateLimited) as refused:
            await http.get(url)
    assert refused.value.until == start + 86400


async def test_workday_computed_backoff_steps_to_a_day_at_max_strikes(
    settings: Settings, respx_mock: respx.MockRouter, tmp_path: Path
) -> None:
    clock = Clock()
    start = clock.now
    path = tmp_path / "workday.json"
    path.write_text('{"strikes": 4}')
    url = "https://acme.wd5.myworkdayjobs.com/jobs"
    respx_mock.get(url).respond(429)

    async with workday_client(settings, clock, path=path) as http:
        await http.get(url)
        with pytest.raises(RateLimited) as refused:
            await http.get(url)
        assert refused.value.until == start + 960

        clock.now = start + 961
        await http.get(url)
        with pytest.raises(RateLimited) as refused:
            await http.get(url)
    assert refused.value.until == start + 961 + 86400


@pytest.mark.parametrize(("strikes", "cooldown"), [("1e300", 86400), ("-5", 60)])
async def test_a_huge_or_negative_strike_count_in_the_pace_file_is_clamped(
    settings: Settings,
    respx_mock: respx.MockRouter,
    tmp_path: Path,
    strikes: str,
    cooldown: int,
) -> None:
    clock = Clock()
    path = tmp_path / "workday.json"
    path.write_text('{"strikes": ' + strikes + "}")
    url = "https://acme.wd5.myworkdayjobs.com/jobs"
    respx_mock.get(url).respond(429)

    async with workday_client(settings, clock, path=path) as http:
        assert (await http.get(url)).status_code == 429
        with pytest.raises(RateLimited) as refused:
            await http.get(url)
    assert refused.value.until == clock.now + cooldown


async def test_a_far_future_cooldown_in_the_pace_file_reopens_within_a_day(
    settings: Settings, respx_mock: respx.MockRouter, tmp_path: Path
) -> None:
    clock = Clock()
    start = clock.now
    path = tmp_path / "workday.json"
    path.write_text(json.dumps({"cooldown_until": start + 10 * 86400}))
    url = "https://acme.wd5.myworkdayjobs.com/jobs"
    route = respx_mock.get(url).respond(200)

    async with workday_client(settings, clock, path=path) as http:
        with pytest.raises(RateLimited) as refused:
            await http.get(url)
        assert refused.value.until == start + 86400
        assert json.loads(path.read_text())["cooldown_until"] == start + 86400

        clock.now = start + 86401
        assert (await http.get(url)).status_code == 200
    assert route.call_count == 1


@pytest.mark.parametrize(("field", "until"), [("strikes", 86400), ("cooldown_until", 86400)])
async def test_a_huge_int_in_the_pace_file_is_clamped(
    settings: Settings, respx_mock: respx.MockRouter, tmp_path: Path, field: str, until: int
) -> None:
    clock = Clock()
    path = tmp_path / "workday.json"
    path.write_text('{"' + field + '": 1' + "0" * 400 + "}")
    url = "https://acme.wd5.myworkdayjobs.com/jobs"
    respx_mock.get(url).respond(429)

    async with workday_client(settings, clock, path=path) as http:
        if field == "strikes":
            assert (await http.get(url)).status_code == 429
        with pytest.raises(RateLimited) as refused:
            await http.get(url)
    assert refused.value.until == clock.now + until


async def test_a_pace_file_that_cannot_be_locked_falls_back_to_local_pacing(
    settings: Settings,
    respx_mock: respx.MockRouter,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def cannot_lock(fd: int, operation: int) -> None:
        raise OSError(errno.ENOLCK, "no locks available")

    monkeypatch.setattr("teky.http.fcntl.flock", cannot_lock)
    clock = Clock()
    respx_mock.get("https://acme.wd5.myworkdayjobs.com/a").respond(200)

    async with workday_client(settings, clock, path=tmp_path / "workday.json") as http:
        assert (await http.get("https://acme.wd5.myworkdayjobs.com/a")).status_code == 200
        assert (await http.get("https://acme.wd5.myworkdayjobs.com/a")).status_code == 200
    assert clock.sleeps == [3.0]


async def test_other_hosts_keep_retrying_a_429_while_workday_is_cooling_down(
    settings: Settings, respx_mock: respx.MockRouter
) -> None:
    clock = Clock()
    respx_mock.get("https://acme.wd5.myworkdayjobs.com/jobs").respond(429)
    lever = respx_mock.get("https://api.lever.co/x").mock(
        side_effect=[httpx.Response(429), httpx.Response(200)]
    )

    async with workday_client(settings, clock) as http:
        await http.get("https://acme.wd5.myworkdayjobs.com/jobs")
        assert (await http.get("https://api.lever.co/x")).status_code == 200
    assert lever.call_count == 2


async def test_workday_pace_is_shared_through_the_pace_file(
    settings: Settings, respx_mock: respx.MockRouter, tmp_path: Path
) -> None:
    clock_a, clock_b = Clock(), Clock()
    path = tmp_path / "pace" / "workday.json"
    path.parent.mkdir()
    respx_mock.get("https://acme.wd5.myworkdayjobs.com/a").respond(200)
    respx_mock.get("https://globex.wd1.myworkdayjobs.com/b").respond(429)

    async with (
        workday_client(settings, clock_a, path=path) as one,
        workday_client(settings, clock_b, path=path) as two,
    ):
        await one.get("https://acme.wd5.myworkdayjobs.com/a")
        await two.get("https://acme.wd5.myworkdayjobs.com/a")
        assert clock_b.sleeps == [3.0]

        await two.get("https://globex.wd1.myworkdayjobs.com/b")
        with pytest.raises(RateLimited):
            await one.get("https://acme.wd5.myworkdayjobs.com/a")
    assert json.loads(path.read_text())["strikes"] == 1


@pytest.mark.parametrize("content", ["", "{not json", "[]", '{"next_at": "soon", "strikes": null}'])
async def test_a_damaged_pace_file_counts_as_empty(
    settings: Settings, respx_mock: respx.MockRouter, tmp_path: Path, content: str
) -> None:
    clock = Clock()
    path = tmp_path / "workday.json"
    path.write_text(content)
    respx_mock.get("https://acme.wd5.myworkdayjobs.com/a").respond(200)

    async with workday_client(settings, clock, path=path) as http:
        assert (await http.get("https://acme.wd5.myworkdayjobs.com/a")).status_code == 200
    assert clock.sleeps == []


async def test_an_unusable_pace_file_does_not_stop_requests(
    settings: Settings, respx_mock: respx.MockRouter, tmp_path: Path
) -> None:
    clock = Clock()
    respx_mock.get("https://acme.wd5.myworkdayjobs.com/a").respond(200)

    async with workday_client(settings, clock, path=tmp_path / "missing" / "workday.json") as http:
        assert (await http.get("https://acme.wd5.myworkdayjobs.com/a")).status_code == 200
        await http.get("https://acme.wd5.myworkdayjobs.com/a")
    assert clock.sleeps == [3.0]


async def test_the_workday_pacer_accepts_again_once_the_cooldown_is_over(
    settings: Settings, respx_mock: respx.MockRouter
) -> None:
    clock = Clock()
    pacer = WorkdayPacer(3.0, clock=clock, sleep=clock.sleep)
    assert pacer.accepting()
    url = "https://acme.wd5.myworkdayjobs.com/jobs"
    respx_mock.get(url).mock(side_effect=[httpx.Response(429), httpx.Response(429)])
    limiter = HostRateLimiter(1000.0, 100, sleep=clock.sleep)

    async with create_http_client(
        settings, limiter=limiter, sleep=clock.sleep, pacer=pacer
    ) as http:
        await http.get(url)
        assert not pacer.accepting()
        # No request has got through since, and none has to.
        clock.now += 61
        assert pacer.accepting()
        await http.get(url)
        assert not pacer.accepting()
        # The second strike doubles the cooldown.
        clock.now += 61
        assert not pacer.accepting()
        clock.now += 60
        assert pacer.accepting()


WD_HOST = "acme.wd5.myworkdayjobs.com"


async def test_a_short_cooldown_is_waited_out_through_the_pacers_sleep() -> None:
    clock = Clock()
    pacer = WorkdayPacer(3.0, clock=clock, sleep=clock.sleep)
    assert await pacer.wait_out_short_cooldown()
    assert clock.sleeps == []

    await pacer.rate_limited(WD_HOST, None)
    clock.now += 10
    assert await pacer.wait_out_short_cooldown()

    assert clock.sleeps == [50.0]
    # The wait took no slot, so the next request is not spaced behind it.
    clock.now += 50
    await pacer.wait_turn(WD_HOST)
    assert clock.sleeps == [50.0]


async def test_a_short_cooldown_at_the_120_second_bound_is_waited_out() -> None:
    clock = Clock()
    pacer = WorkdayPacer(3.0, clock=clock, sleep=clock.sleep)
    await pacer.rate_limited(WD_HOST, None)
    await pacer.rate_limited(WD_HOST, None)

    assert await pacer.wait_out_short_cooldown()

    assert clock.sleeps == [120.0]


async def test_a_cooldown_past_the_short_cooldown_bound_is_not_waited_out() -> None:
    clock = Clock()
    pacer = WorkdayPacer(3.0, clock=clock, sleep=clock.sleep)
    await pacer.rate_limited(WD_HOST, 600.0)

    assert not await pacer.wait_out_short_cooldown()

    assert clock.sleeps == []


async def test_a_short_cooldown_after_the_third_strike_is_not_waited_out() -> None:
    clock = Clock()
    pacer = WorkdayPacer(3.0, clock=clock, sleep=clock.sleep)
    for _ in range(3):
        await pacer.rate_limited(WD_HOST, None)

    assert not await pacer.wait_out_short_cooldown(max_wait=10_000.0)

    assert clock.sleeps == []
