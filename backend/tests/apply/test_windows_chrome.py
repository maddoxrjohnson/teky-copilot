import asyncio
from pathlib import Path

import pytest

from teky.apply import windows_chrome
from teky.apply.windows_chrome import Bridge, devtools_endpoint


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("64174\n/devtools/browser/1892a317\n", (64174, "/devtools/browser/1892a317")),
        ("64174\n", None),
        ("", None),
        ("not-a-port\n/devtools/browser/x\n", None),
    ],
)
def test_devtools_endpoint(tmp_path: Path, text: str, expected: tuple[int, str] | None) -> None:
    port_file = tmp_path / "DevToolsActivePort"
    port_file.write_text(text)
    assert devtools_endpoint(port_file) == expected


def test_devtools_endpoint_before_chrome_writes_it(tmp_path: Path) -> None:
    assert devtools_endpoint(tmp_path / "DevToolsActivePort") is None


def test_unavailable_outside_wsl(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(windows_chrome, "in_wsl", lambda: False)
    assert not windows_chrome.available()


async def test_the_bridge_pairs_a_client_with_the_relay_that_dialed_in() -> None:
    # Stands in for Chrome's DevTools port: answers each line in capitals.
    async def chrome(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        while line := await reader.readline():
            writer.write(line.upper())
            await writer.drain()
        writer.close()

    devtools = await asyncio.start_server(chrome, "127.0.0.1", 0)
    devtools_port = devtools.sockets[0].getsockname()[1]
    bridge = Bridge()
    relay_port, client_port = await bridge.start()

    # What relay.js does on Windows: dial the bridge, then pipe it to Chrome.
    up_reader, up_writer = await asyncio.open_connection("127.0.0.1", relay_port)
    down_reader, down_writer = await asyncio.open_connection("127.0.0.1", devtools_port)

    async def pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        while data := await reader.read(1024):
            writer.write(data)
            await writer.drain()

    relay = [
        asyncio.create_task(pipe(up_reader, down_writer)),
        asyncio.create_task(pipe(down_reader, up_writer)),
    ]
    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", client_port)
        writer.write(b"hello chrome\n")
        await writer.drain()
        assert await asyncio.wait_for(reader.readline(), 5) == b"HELLO CHROME\n"
        writer.close()
    finally:
        for task in relay:
            task.cancel()
        await bridge.close()
        devtools.close()
