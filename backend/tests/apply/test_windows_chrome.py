import asyncio
from pathlib import Path
from typing import cast

import pytest
from playwright.async_api import Playwright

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


async def test_each_window_gets_a_profile_of_its_own(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # A second chrome.exe on a profile in use hands off to the running Chrome and exits.
    launched: list[str] = []

    class Process:
        returncode: int | None = None

        def terminate(self) -> None:
            self.returncode = 0

        async def wait(self) -> int:
            return 0

    async def exec_(*args: str, **_: object) -> Process:
        [profile] = [a.split("\\")[-1] for a in args if a.startswith("--user-data-dir=")]
        launched.append(profile)
        (tmp_path / "Teky" / profile).mkdir(parents=True)
        return Process()

    monkeypatch.setattr(windows_chrome, "available", lambda: True)
    monkeypatch.setattr(windows_chrome, "chrome_exe", lambda: Path("chrome.exe"))
    monkeypatch.setattr(windows_chrome, "_local_app_data", lambda: (r"C:\T", tmp_path / "Teky"))
    monkeypatch.setattr(windows_chrome, "_START_TIMEOUT_S", 0.2)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", exec_)

    for _ in range(2):
        with pytest.raises(windows_chrome.WindowsChromeUnavailable):
            async with windows_chrome.windows_chrome(cast(Playwright, None)):
                pass

    assert len(set(launched)) == 2
    assert all(p.startswith("chrome-profile-") for p in launched)
    # Cleared away once the window is done with.
    assert not [p for p in (tmp_path / "Teky").iterdir() if p.is_dir()]
