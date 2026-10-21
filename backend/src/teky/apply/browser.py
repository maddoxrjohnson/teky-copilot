import asyncio
import ipaddress
import os
import random
import re
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

import structlog
from playwright.async_api import (
    Browser,
    BrowserContext,
    Page,
    Playwright,
    Request,
    Route,
    async_playwright,
)

from teky import http
from teky.config import Settings
from teky.http import BLOCKED_DOMAINS, BLOCKED_IN_ANY_COUNTRY, is_blocked_host, is_public_address
from teky.observability.metrics import BLOCKED_HOSTS

log = structlog.get_logger()

ACTION_TIMEOUT_MS = 15_000
NAVIGATION_TIMEOUT_MS = 45_000


def resolver_rules() -> str:
    # Chromium follows redirects without consulting Playwright's routes, so a redirect to a
    # blocked platform would slip past them. Failing the DNS lookup stops that hop as well.
    patterns = [p for domain in sorted(BLOCKED_DOMAINS) for p in (domain, f"*.{domain}")]
    patterns += [
        p for brand in sorted(BLOCKED_IN_ANY_COUNTRY) for p in (f"{brand}.*", f"*.{brand}.*")
    ]
    return ", ".join(f"MAP {pattern} ~NOTFOUND" for pattern in patterns)


def _without_query(url: str) -> str:
    # Query strings on these platforms can carry search terms, names or tracking ids.
    return urlsplit(url)._replace(query="", fragment="").geturl()


WINDOW = {"left": 40, "top": 40, "width": 1300, "height": 1000}


async def launch_browser(playwright: Playwright, *, headless: bool = True) -> Browser:
    args = [f"--host-resolver-rules={resolver_rules()}"]
    if not headless:
        args += [
            f"--window-position={WINDOW['left']},{WINDOW['top']}",
            f"--window-size={WINDOW['width']},{WINDOW['height']}",
        ]
    return await playwright.chromium.launch(headless=headless, args=args)


async def show_window(page: Page) -> None:
    """Size and raise a visible window. Under WSLg one can open as a 32px square off the screen,
    which the user can see in the taskbar but never switch to."""
    cdp = await page.context.new_cdp_session(page)
    try:
        window = await cdp.send("Browser.getWindowForTarget")
        await cdp.send(
            "Browser.setWindowBounds",
            {"windowId": window["windowId"], "bounds": {"windowState": "normal"}},
        )
        await cdp.send(
            "Browser.setWindowBounds", {"windowId": window["windowId"], "bounds": WINDOW}
        )
    finally:
        await cdp.detach()
    await page.bring_to_front()


async def hide_window(page: Page) -> None:
    """Park a window off the screen while it's filled in, so it's shown once, complete.
    Minimized would stop Chrome drawing it, and Playwright waits on drawing before each click."""
    cdp = await page.context.new_cdp_session(page)
    try:
        window = await cdp.send("Browser.getWindowForTarget")
        await cdp.send(
            "Browser.setWindowBounds",
            {"windowId": window["windowId"], "bounds": {**WINDOW, "left": -10000, "top": -10000}},
        )
    finally:
        await cdp.detach()


class _Guard:
    """Aborts requests to the blocked platforms and to anything that isn't on the internet.

    A careers page from an email is untrusted. Without the address check it could point this
    browser at the dashboard API on localhost or a box on the LAN, the same way http.py's
    PublicOnlyBackend stops the HTTP client. Chromium resolves the name again itself, so this
    narrows what a hostile page can reach rather than pinning the address.
    """

    def __init__(self, allowed_hosts: frozenset[str]) -> None:
        self.allowed_hosts = allowed_hosts
        self._public: dict[str, bool] = {}

    async def __call__(self, route: Route) -> None:
        url = route.request.url
        host = (urlsplit(url).hostname or "").lower().rstrip(".")
        if is_blocked_host(host):
            BLOCKED_HOSTS.labels("browser").inc()
            log.warning("apply.blocked_request", host=host, url=_without_query(url))
            await route.abort("blockedbyclient")
        elif host and not await self._is_public(host, urlsplit(url).port or 443):
            log.warning("apply.private_request", host=host, url=_without_query(url))
            await route.abort("addressunreachable")
        else:
            await route.fallback()

    async def _is_public(self, host: str, port: int) -> bool:
        if host in self.allowed_hosts:
            return True
        if host not in self._public:
            try:
                addresses = [str(ipaddress.ip_address(host.strip("[]")))]
            except ValueError:
                try:
                    addresses = await http.resolve(host, port)
                except OSError:
                    # Chromium won't resolve it either, so the request fails on its own.
                    return True
            self._public[host] = all(is_public_address(a) for a in addresses)
        return self._public[host]


async def new_context(
    browser: Browser,
    *,
    blocked: list[str] | None = None,
    allowed_hosts: frozenset[str] = frozenset(),
) -> BrowserContext:
    """A fresh context that won't talk to the blocked platforms or to private addresses.

    Every request to a blocked platform, whether the route or the resolver rules stopped it, is
    appended to `blocked` when that's given. `allowed_hosts` are private hosts let through.
    """
    # Service workers can fetch past context routes, so they're switched off.
    context = await browser.new_context(
        service_workers="block", accept_downloads=False, viewport={"width": 1280, "height": 900}
    )
    context.set_default_timeout(ACTION_TIMEOUT_MS)
    context.set_default_navigation_timeout(NAVIGATION_TIMEOUT_MS)
    await context.route("**/*", _Guard(allowed_hosts))
    if blocked is not None:

        def record(request: Request) -> None:
            if is_blocked_host(urlsplit(request.url).hostname or ""):
                blocked.append(request.url)

        context.on("requestfailed", record)
    return context


@asynccontextmanager
async def open_browser(
    settings: Settings, *, headless: bool | None = None
) -> AsyncIterator[Browser]:
    async with async_playwright() as playwright:
        browser = await launch_browser(
            playwright, headless=settings.apply_headless if headless is None else headless
        )
        try:
            yield browser
        finally:
            await browser.close()


def has_display() -> bool:
    """Whether a window opened here would show up on the user's screen (WSLg counts)."""
    return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


def artifacts_for(artifacts_dir: Path, application_id: uuid.UUID | str) -> Path:
    return artifacts_dir / "applications" / str(application_id)


@dataclass
class ApplySession:
    """One application's browser context and page, and where its evidence goes."""

    context: BrowserContext
    page: Page
    artifacts: Path
    blocked: list[str] = field(default_factory=list)
    screenshots: list[Path] = field(default_factory=list)

    @property
    def trace_path(self) -> Path:
        return self.artifacts / "trace.zip"

    async def screenshot(self, name: str) -> Path:
        slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "page"
        path = self.artifacts / f"{len(self.screenshots) + 1:02d}-{slug}.png"
        await self.page.screenshot(path=path, full_page=True)
        self.screenshots.append(path)
        return path


@asynccontextmanager
async def application_session(
    browser: Browser,
    artifacts_dir: Path,
    application_id: uuid.UUID | str,
    *,
    trace: bool = True,
    allowed_hosts: frozenset[str] = frozenset(),
) -> AsyncIterator[ApplySession]:
    """A context of its own for one application, closed with its trace saved on the way out.

    The trace is kept whether or not the attempt worked: a "submitted" the company never
    received is exactly when it's wanted.
    """
    artifacts = artifacts_for(artifacts_dir, application_id)
    artifacts.mkdir(parents=True, exist_ok=True)
    blocked: list[str] = []
    context = await new_context(browser, blocked=blocked, allowed_hosts=allowed_hosts)
    try:
        if trace:
            await context.tracing.start(screenshots=True, snapshots=True)
        session = ApplySession(context, await context.new_page(), artifacts, blocked)
        try:
            yield session
        finally:
            if trace:
                await context.tracing.stop(path=session.trace_path)
    finally:
        await context.close()
        if blocked:
            log.warning("apply.blocked_during_session", urls=[_without_query(u) for u in blocked])


async def pause(low: float = 0.2, high: float = 0.7) -> None:
    """A short, uneven gap between actions, the way a person moves from field to field."""
    await asyncio.sleep(random.uniform(low, high))
