"""The proxy every browser context's traffic goes through, so no page reaches this machine or
its network, whichever way the request is made.

Playwright's routes never see a redirect hop, a WebSocket or Chromium's own fetches (a
certificate's missing issuer, for one), and Chromium looks a name up again after a route has
checked it. Chromium hands a SOCKS5 proxy the name rather than an address, so http.py's
PublicOnlyBackend resolves it here, once, and connects to the very address it checked.
"""

import asyncio
import socket

import httpcore
import structlog

from teky.http import PrivateAddressError, PublicOnlyBackend, is_blocked_host
from teky.observability.metrics import BLOCKED_HOSTS

log = structlog.get_logger()

_CONNECT_TIMEOUT_S = 10.0
_CHUNK = 65536
# SOCKS5 reply codes (RFC 1928). Chromium shows any refusal as ERR_SOCKS_CONNECTION_FAILED.
_SUCCEEDED, _NOT_ALLOWED, _UNREACHABLE, _UNSUPPORTED = 0, 2, 4, 7
_CONNECT = 1


def _reply(code: int) -> bytes:
    return bytes([5, code, 0, 1, 0, 0, 0, 0, 0, 0])


class PublicOnlyProxy:
    """A SOCKS5 proxy on a loopback port of its own, for one browser context."""

    def __init__(self, backend: PublicOnlyBackend) -> None:
        self.backend = backend
        self.url = ""
        self._server: asyncio.Server | None = None
        self._connections: set[asyncio.Task[None]] = set()
        self._closed = False

    async def start(self) -> str:
        """Starts listening; the URL for the context's proxy setting."""
        self._server = await asyncio.start_server(self._serve, "127.0.0.1", 0)
        self.url = f"socks5://127.0.0.1:{self._server.sockets[0].getsockname()[1]}"
        return self.url

    def close(self) -> None:
        """Stops listening and drops every connection still open."""
        self._closed = True
        if self._server is not None:
            self._server.close()
        for task in self._connections:
            task.cancel()

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        if self._closed or task is None:
            writer.close()
            return
        self._connections.add(task)
        try:
            target = await _request(reader, writer)
            if target is None:
                return
            upstream = await self._open(*target)
            if isinstance(upstream, int):
                writer.write(_reply(upstream))
                return
            try:
                writer.write(_reply(_SUCCEEDED))
                await _relay(reader, writer, upstream)
            finally:
                await upstream.aclose()
        except (OSError, EOFError, ValueError, httpcore.NetworkError):
            # Chromium dropped the connection, or what came in wasn't SOCKS5.
            pass
        finally:
            self._connections.discard(task)
            writer.close()

    async def _open(self, host: str, port: int) -> httpcore.AsyncNetworkStream | int:
        """A connection to the host, or the reply code that refuses it."""
        name = host.lower().rstrip(".")
        if is_blocked_host(name):
            BLOCKED_HOSTS.labels("browser").inc()
            log.warning("apply.proxy_refused", host=name, port=port, why="blocked")
            return _NOT_ALLOWED
        try:
            return await self.backend.connect_tcp(host, port, timeout=_CONNECT_TIMEOUT_S)
        except PrivateAddressError as exc:
            log.warning(
                "apply.proxy_refused", host=name, port=port, why="private", address=exc.address
            )
            return _NOT_ALLOWED
        except (OSError, httpcore.ConnectError, httpcore.ConnectTimeout) as exc:
            # Chromium only sees the refusal, so the real reason is kept here.
            log.info("apply.proxy_unreachable", host=name, port=port, error=repr(exc))
            return _UNREACHABLE


async def _request(
    reader: asyncio.StreamReader, writer: asyncio.StreamWriter
) -> tuple[str, int] | None:
    """The host and port a SOCKS5 client asks to connect to; None once it has been turned away."""
    version, methods = await reader.readexactly(2)
    if version != 5:
        return None
    await reader.readexactly(methods)
    writer.write(b"\x05\x00")  # no authentication
    _, command, _, kind = await reader.readexactly(4)
    if kind == 1:
        host = socket.inet_ntop(socket.AF_INET, await reader.readexactly(4))
    elif kind == 3:
        (size,) = await reader.readexactly(1)
        host = (await reader.readexactly(size)).decode("ascii")
    elif kind == 4:
        host = socket.inet_ntop(socket.AF_INET6, await reader.readexactly(16))
    else:
        return None
    port = int.from_bytes(await reader.readexactly(2), "big")
    if command != _CONNECT:
        writer.write(_reply(_UNSUPPORTED))
        return None
    return host, port


async def _relay(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    upstream: httpcore.AsyncNetworkStream,
) -> None:
    async def up() -> None:
        while data := await reader.read(_CHUNK):
            await upstream.write(data)

    async def down() -> None:
        while data := await upstream.read(_CHUNK):
            writer.write(data)
            await writer.drain()

    pipes = [asyncio.create_task(up()), asyncio.create_task(down())]
    try:
        # Chromium never half-closes a socket, so either side finishing ends the connection.
        await asyncio.wait(pipes, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for pipe in pipes:
            pipe.cancel()
        await asyncio.gather(*pipes, return_exceptions=True)
