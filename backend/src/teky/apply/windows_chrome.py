"""The handoff window in the user's own Windows Chrome, for a Teky running inside WSL.

WSLg draws Linux windows on the Windows desktop, and after the PC sleeps it can stop drawing
them for good: the browser runs, filled in, and nothing shows. Chrome on Windows doesn't depend
on it. Chrome there only listens on Windows' loopback, which WSL can't reach under NAT
networking, while Windows can reach WSL's. So a small Node relay on Windows dials into a bridge
here and forwards to Chrome's DevTools port, and Playwright drives Chrome through that.

Each window's Chrome runs in a fresh profile of its own, signed in to nothing, with the same
host resolver rules as every other Teky browser, so the blocked platforms stay unreachable.
"""

import asyncio
import contextlib
import shutil
import subprocess
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path

import structlog
from playwright.async_api import Browser, Playwright

from teky.apply.browser import PROXIED_ONLY_ARGS, WINDOW, has_display, resolver_rules
from teky.config import Settings

log = structlog.get_logger()

CHROME_PATHS = (
    Path("/mnt/c/Program Files/Google/Chrome/Application/chrome.exe"),
    Path("/mnt/c/Program Files (x86)/Google/Chrome/Application/chrome.exe"),
)
_START_TIMEOUT_S = 15.0

# Dials the bridge in WSL and, once Playwright speaks, Chrome's DevTools port, then pipes the
# two together. A fresh dial waits for the next connection.
RELAY_JS = r"""
const net = require("net");
const [bridgePort, chromePort] = process.argv.slice(2).map(Number);
function dial() {
  const up = net.connect(bridgePort, "127.0.0.1");
  up.on("error", () => setTimeout(dial, 500));
  up.once("data", (first) => {
    dial();
    const down = net.connect(chromePort, "127.0.0.1", () => {
      down.write(first);
      up.pipe(down);
      down.pipe(up);
    });
    const done = () => { up.destroy(); down.destroy(); };
    down.on("error", done);
    down.on("close", done);
    up.on("close", done);
  });
}
dial();
"""


class WindowsChromeUnavailable(Exception):
    pass


def in_wsl() -> bool:
    try:
        return "microsoft" in Path("/proc/version").read_text().casefold()
    except OSError:
        return False


def chrome_exe() -> Path | None:
    return next((p for p in CHROME_PATHS if p.is_file()), None)


def available() -> bool:
    return in_wsl() and chrome_exe() is not None and shutil.which("node.exe") is not None


def can_open_window(settings: Settings) -> bool:
    """Whether a handed-over form can open in a window on the user's screen."""
    # The display check first: available() reads /proc and searches the Windows PATH, slow
    # enough to stall the event loop on every settings fetch.
    return not settings.demo and (has_display() or available())


@cache
def _local_app_data() -> tuple[str, Path]:
    """Windows' %LOCALAPPDATA%\\Teky, as Windows and as WSL see it."""
    windows = subprocess.run(
        ["cmd.exe", "/c", "echo %LOCALAPPDATA%"], capture_output=True, text=True, check=True
    ).stdout.strip()
    here = subprocess.run(
        ["wslpath", "-u", windows], capture_output=True, text=True, check=True
    ).stdout.strip()
    return rf"{windows}\Teky", Path(here) / "Teky"


def devtools_endpoint(port_file: Path) -> tuple[int, str] | None:
    """Chrome writes its DevTools port and browser path here once it's listening."""
    try:
        lines = port_file.read_text().split()
    except OSError:
        return None
    if len(lines) < 2 or not lines[0].isdigit():
        return None
    return int(lines[0]), lines[1]


@dataclass
class Bridge:
    """Pairs each connection from Playwright with the next one the relay dials in."""

    dialed: asyncio.Queue[tuple[asyncio.StreamReader, asyncio.StreamWriter]] = field(
        default_factory=asyncio.Queue
    )
    servers: list[asyncio.Server] = field(default_factory=list)

    async def start(self) -> tuple[int, int]:
        relay = await asyncio.start_server(self._from_relay, "127.0.0.1", 0)
        client = await asyncio.start_server(self._from_client, "127.0.0.1", 0)
        self.servers = [relay, client]
        return relay.sockets[0].getsockname()[1], client.sockets[0].getsockname()[1]

    async def close(self) -> None:
        for server in self.servers:
            server.close()
        while not self.dialed.empty():
            self.dialed.get_nowait()[1].close()

    async def _from_relay(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await self.dialed.put((reader, writer))

    async def _from_client(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        up_reader, up_writer = await self.dialed.get()
        await asyncio.gather(
            _pump(reader, up_writer), _pump(up_reader, writer), return_exceptions=True
        )


async def _pump(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        while data := await reader.read(65536):
            writer.write(data)
            await writer.drain()
    finally:
        writer.close()


@contextlib.asynccontextmanager
async def windows_chrome(playwright: Playwright) -> AsyncIterator[Browser]:
    chrome = chrome_exe()
    if not available() or chrome is None:
        raise WindowsChromeUnavailable("Chrome and Node.js on Windows are needed")
    windows_dir, here_dir = _local_app_data()
    here_dir.mkdir(parents=True, exist_ok=True)
    (here_dir / "relay.js").write_text(RELAY_JS)
    # A second chrome.exe on a profile already in use hands its window to the Chrome running
    # there and exits, which would leave this one waiting on a port file that never comes.
    profile = f"chrome-profile-{uuid.uuid4().hex[:12]}"
    port_file = here_dir / profile / "DevToolsActivePort"

    process = await asyncio.create_subprocess_exec(
        *[
            str(chrome),
            "--remote-debugging-port=0",
            rf"--user-data-dir={windows_dir}\{profile}",
            "--no-first-run",
            "--no-default-browser-check",
            # The window fills while minimized; Playwright's own launches set these too.
            "--disable-backgrounding-occluded-windows",
            "--disable-renderer-backgrounding",
            "--disable-background-timer-throttling",
            f"--host-resolver-rules={resolver_rules()}",
            *PROXIED_ONLY_ARGS,
            f"--window-position={WINDOW['left']},{WINDOW['top']}",
            f"--window-size={WINDOW['width']},{WINDOW['height']}",
            # The handoff's own context opens the one window the user needs.
            "--no-startup-window",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    bridge = Bridge()
    relay: asyncio.subprocess.Process | None = None
    try:
        endpoint = None
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _START_TIMEOUT_S
        while endpoint is None:
            if loop.time() > deadline:
                raise WindowsChromeUnavailable("Chrome on Windows didn't open its DevTools port")
            await asyncio.sleep(0.1)
            endpoint = devtools_endpoint(port_file)
        chrome_port, browser_path = endpoint
        relay_port, client_port = await bridge.start()
        relay = await asyncio.create_subprocess_exec(
            "node.exe",
            rf"{windows_dir}\relay.js",
            str(relay_port),
            str(chrome_port),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        browser = await playwright.chromium.connect_over_cdp(
            f"ws://127.0.0.1:{client_port}{browser_path}"
        )
        try:
            yield browser
        finally:
            # Over CDP, close() only disconnects; this closes Chrome itself.
            with contextlib.suppress(Exception):
                session = await browser.new_browser_cdp_session()
                await session.send("Browser.close")
            with contextlib.suppress(Exception):
                await browser.close()
    finally:
        for child in (relay, process):
            if child is not None and child.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    child.terminate()
        await bridge.close()
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(process.wait(), 5)
        # Chrome on Windows can hold its files a moment longer; a leftover is only disk space.
        shutil.rmtree(here_dir / profile, ignore_errors=True)
