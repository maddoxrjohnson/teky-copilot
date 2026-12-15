from collections.abc import Iterable

import httpcore
import httpx
import pytest

from teky.config import Settings
from teky.http import (
    BlockedHostError,
    OfflineError,
    PrivateAddressError,
    PublicOnlyBackend,
    PublicOnlyTransport,
    RefusedHost,
    create_http_client,
    is_public_address,
)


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


def guarded(
    records: dict[str, list[list[str]]], allowed: frozenset[str] = frozenset()
) -> tuple[httpx.AsyncClient, Recorder]:
    # Each lookup of a name takes the next answer, the way a TTL-0 record can change.
    async def resolver(host: str, port: int) -> list[str]:
        answers = records[host]
        return answers.pop(0) if len(answers) > 1 else answers[0]

    inner = Recorder()
    backend = PublicOnlyBackend(allowed_hosts=allowed, resolver=resolver, inner=inner)
    return httpx.AsyncClient(transport=PublicOnlyTransport(backend)), inner


@pytest.mark.parametrize(
    "address",
    [
        "127.0.0.1",
        "10.0.0.8",
        "172.16.4.4",
        "192.168.1.1",
        "169.254.169.254",
        "0.0.0.0",
        "::1",
        "fe80::1",
        "fd00::1",
        "::ffff:127.0.0.1",
        "100.64.0.1",
        "224.0.0.1",
        # IPv4 carried inside IPv6: NAT64, IPv4-compatible and IPv4-translated.
        "64:ff9b::a9fe:a9fe",
        "64:ff9b:1::808:808",
        "::a9fe:a9fe",
        "::ffff:0:a9fe:a9fe",
        # 6to4 and Teredo relays are refused whatever address they carry.
        "2002:a9fe:a9fe::1",
        "2002:808:808::1",
        "2001:0:4136:e378:8000:63bf:5601:5601",
        "2001:0:4136:e378:8000:63bf:f7f7:f7f7",
        "fec0::1",
        "4000::1",
    ],
)
def test_private_and_special_addresses_are_not_public(address: str) -> None:
    assert not is_public_address(address)


@pytest.mark.parametrize(
    "address",
    [
        "93.184.216.34",
        "2606:2800:220:1:248:1893:25c8:1946",
        "64:ff9b::808:808",
    ],
)
def test_internet_addresses_are_public(address: str) -> None:
    assert is_public_address(address)


async def test_a_name_resolving_to_a_private_address_is_refused() -> None:
    http, inner = guarded({"jobs.example.com": [["93.184.216.34", "10.1.2.3"]]})
    async with http:
        with pytest.raises(PrivateAddressError, match=r"10\.1\.2\.3"):
            await http.get("http://jobs.example.com/apply")
    assert inner.connected == []


async def test_the_connection_goes_to_the_address_that_was_checked() -> None:
    http, inner = guarded({"rebind.example.com": [["93.184.216.34"], ["127.0.0.1"]]})
    async with http:
        assert (await http.get("http://rebind.example.com/")).text == "ok"
        with pytest.raises(PrivateAddressError, match=r"127\.0\.0\.1"):
            await http.get("http://rebind.example.com/")
    assert inner.connected == ["93.184.216.34"]


async def test_literal_addresses_skip_dns_and_are_checked() -> None:
    http, inner = guarded({})
    async with http:
        with pytest.raises(PrivateAddressError):
            await http.get("http://169.254.169.254/latest/meta-data/")
        with pytest.raises(PrivateAddressError):
            await http.get("http://[::1]:5432/")
    assert inner.connected == []


async def test_public_hosts_and_allowed_private_ones_go_through() -> None:
    records = {"boards.example.com": [["93.184.216.34"]], "ollama.lan": [["192.168.1.20"]]}
    http, inner = guarded(records, allowed=frozenset({"ollama.lan"}))
    async with http:
        assert (await http.get("http://boards.example.com/")).text == "ok"
        assert (await http.get("http://ollama.lan:11434/")).text == "ok"
    assert inner.connected == ["93.184.216.34", "ollama.lan"]


async def test_every_refusal_is_a_refused_host_so_callers_already_skip_it() -> None:
    http, _ = guarded({"x.example.com": [["127.0.0.1"]]})
    async with http:
        with pytest.raises(RefusedHost):
            await http.get("http://x.example.com/")


async def test_the_real_client_checks_addresses(settings: Settings) -> None:
    async with create_http_client(settings) as http:
        with pytest.raises(PrivateAddressError):
            await http.get("http://127.0.0.1:9/")


async def test_the_platform_denylist_still_applies(settings: Settings) -> None:
    async with create_http_client(settings) as http:
        with pytest.raises(BlockedHostError, match="never talks"):
            await http.get("https://www.linkedin.com/jobs/view/1")


async def test_demo_mode_makes_no_requests(settings: Settings) -> None:
    async with create_http_client(settings.model_copy(update={"demo": True})) as http:
        with pytest.raises(OfflineError):
            await http.get("https://boards-api.greenhouse.io/v1/boards/acme/jobs")
