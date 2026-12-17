import asyncio
import ipaddress
from collections.abc import AsyncIterator, Iterable
from urllib.parse import urlsplit

import httpcore
import pytest
from playwright.async_api import Browser
from structlog.testing import capture_logs

from teky.apply.browser import new_context
from teky.apply.proxy import PublicOnlyProxy
from teky.http import PublicOnlyBackend
from tests.apply.mock_ats import LOCAL, MockATS


class Recorder(httpcore.AsyncNetworkBackend):
    """Answers every connection with a 200 and remembers which address it was opened to."""

    def __init__(self) -> None:
        self.connected: list[str] = []

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,  # noqa: ASYNC109 (httpcore names it)
        local_address: str | None = None,
        socket_options: Iterable[httpcore.SOCKET_OPTION] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        self.connected.append(host)
        response = b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok"
        return await httpcore.AsyncMockBackend([response]).connect_tcp(host, port)


async def started(
    records: dict[str, list[list[str]]], allowed: frozenset[str] = frozenset()
) -> tuple[PublicOnlyProxy, Recorder, list[str]]:
    lookups: list[str] = []

    # Each lookup of a name takes the next answer, the way a TTL-0 record can change.
    async def resolver(host: str, port: int) -> list[str]:
        lookups.append(host)
        if host not in records:
            raise OSError(f"no such host {host}")
        answers = records[host]
        return answers.pop(0) if len(answers) > 1 else answers[0]

    inner = Recorder()
    proxy = PublicOnlyProxy(
        PublicOnlyBackend(allowed_hosts=allowed, resolver=resolver, inner=inner)
    )
    await proxy.start()
    return proxy, inner, lookups


async def socks_connect(
    proxy: PublicOnlyProxy, host: str, port: int = 443, *, command: int = 1
) -> tuple[int, asyncio.StreamReader, asyncio.StreamWriter]:
    """Asks the proxy for a connection the way Chromium does, by name, or by address when `host`
    is one; the SOCKS5 reply code."""
    reader, writer = await asyncio.open_connection("127.0.0.1", urlsplit(proxy.url).port)
    try:
        packed = ipaddress.ip_address(host).packed
        target = bytes([1 if len(packed) == 4 else 4]) + packed
    except ValueError:
        target = bytes([3, len(host)]) + host.encode()
    writer.write(b"\x05\x01\x00" + bytes([5, command, 0]) + target)
    writer.write(port.to_bytes(2, "big"))
    assert await reader.readexactly(2) == b"\x05\x00"
    reply = await reader.readexactly(10)
    return reply[1], reader, writer


@pytest.mark.public_network
async def test_the_proxy_connects_to_the_address_it_checked() -> None:
    proxy, inner, lookups = await started(
        {"rebind.example.com": [["93.184.216.34"], ["127.0.0.1"]]}
    )
    try:
        code, reader, writer = await socks_connect(proxy, "rebind.example.com")
        assert code == 0
        writer.write(b"GET / HTTP/1.1\r\nHost: rebind.example.com\r\n\r\n")
        assert (await reader.read()).endswith(b"\r\n\r\nok")
        writer.close()
    finally:
        proxy.close()
    assert lookups == ["rebind.example.com"]
    assert inner.connected == ["93.184.216.34"]


@pytest.mark.public_network
@pytest.mark.parametrize(
    ("host", "code", "why"),
    [
        ("intranet.example.com", 2, "private"),
        ("169.254.169.254", 2, "private"),
        ("www.linkedin.com", 2, "blocked"),
        ("gone.example.com", 4, None),
    ],
)
async def test_the_proxy_refuses_what_a_page_must_not_reach(
    host: str, code: int, why: str | None
) -> None:
    proxy, inner, lookups = await started({"intranet.example.com": [["93.184.216.34", "10.1.2.3"]]})
    try:
        with capture_logs() as logs:
            got, reader, writer = await socks_connect(proxy, host)
            assert await reader.read() == b""
            writer.close()
    finally:
        proxy.close()
    assert got == code
    assert inner.connected == []
    refused = [e["why"] for e in logs if e["event"] == "apply.proxy_refused"]
    assert refused == ([why] if why else [])
    if why == "blocked":
        assert lookups == []


@pytest.mark.public_network
@pytest.mark.parametrize(
    ("address", "code"),
    [
        ("169.254.169.254", 2),
        ("::ffff:169.254.169.254", 2),
        ("::1", 2),
        ("93.184.216.34", 0),
        ("2606:2800:220:1:248:1893:25c8:1946", 0),
    ],
)
async def test_the_proxy_judges_an_address_it_is_sent_without_a_name(
    address: str, code: int
) -> None:
    proxy, inner, lookups = await started({})
    try:
        got, _, writer = await socks_connect(proxy, address)
        writer.close()
    finally:
        proxy.close()
    assert got == code
    assert inner.connected == ([address] if code == 0 else [])
    assert lookups == []


async def test_the_proxy_only_opens_connections() -> None:
    proxy, inner, _ = await started({"jobs.example.com": [["93.184.216.34"]]})
    try:
        # 3 is UDP ASSOCIATE.
        code, _, writer = await socks_connect(proxy, "jobs.example.com", command=3)
        writer.close()
    finally:
        proxy.close()
    assert code == 7
    assert inner.connected == []


@pytest.fixture
async def holding_server() -> AsyncIterator[int]:
    """A local server that keeps every connection open until the other end closes it."""

    async def hold(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await reader.read()
        writer.close()

    server = await asyncio.start_server(hold, "127.0.0.1", 0)
    yield server.sockets[0].getsockname()[1]
    server.close()


async def test_closing_the_proxy_ends_its_connections(holding_server: int) -> None:
    proxy = PublicOnlyProxy(PublicOnlyBackend(allowed_hosts=LOCAL))
    await proxy.start()
    code, reader, writer = await socks_connect(proxy, "127.0.0.1", holding_server)
    assert code == 0
    proxy.close()
    assert await asyncio.wait_for(reader.read(), 5) == b""
    writer.close()
    with pytest.raises(ConnectionRefusedError):
        await asyncio.open_connection("127.0.0.1", urlsplit(proxy.url).port)


@pytest.mark.browser
async def test_closing_a_context_closes_its_proxy(
    browser: Browser, ats: MockATS, monkeypatch: pytest.MonkeyPatch
) -> None:
    proxies: list[PublicOnlyProxy] = []
    start = PublicOnlyProxy.start

    async def recorded(self: PublicOnlyProxy) -> str:
        proxies.append(self)
        return await start(self)

    monkeypatch.setattr(PublicOnlyProxy, "start", recorded)
    context = await new_context(browser, allowed_hosts=LOCAL)
    await (await context.new_page()).goto(ats.url("confirmation"))
    await context.close()
    [proxy] = proxies
    with pytest.raises(ConnectionRefusedError):
        await asyncio.open_connection("127.0.0.1", urlsplit(proxy.url).port)
