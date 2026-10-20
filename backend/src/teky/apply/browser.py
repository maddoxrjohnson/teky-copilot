import asyncio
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

from teky.config import Settings
from teky.http import BLOCKED_DOMAINS, BLOCKED_IN_ANY_COUNTRY, is_blocked_host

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


async def launch_browser(playwright: Playwright, *, headless: bool = True) -> Browser:
    return await playwright.chromium.launch(
        headless=headless, args=[f"--host-resolver-rules={resolver_rules()}"]
    )


async def _refuse_blocked(route: Route) -> None:
    host = urlsplit(route.request.url).hostname or ""
    if is_blocked_host(host):
        log.warning("apply.blocked_request", host=host, url=_without_query(route.request.url))
        await route.abort("blockedbyclient")
    else:
        await route.fallback()


async def new_context(browser: Browser, *, blocked: list[str] | None = None) -> BrowserContext:
    """A fresh context that won't talk to the blocked platforms.

    Every request to one of them, whether the route or the resolver rules stopped it, is
    appended to `blocked` when that's given.
    """
    # Service workers can fetch past context routes, so they're switched off.
    context = await browser.new_context(
        service_workers="block", accept_downloads=False, viewport={"width": 1280, "height": 900}
    )
    context.set_default_timeout(ACTION_TIMEOUT_MS)
    context.set_default_navigation_timeout(NAVIGATION_TIMEOUT_MS)
    await context.route("**/*", _refuse_blocked)
    if blocked is not None:

        def record(request: Request) -> None:
            if is_blocked_host(urlsplit(request.url).hostname or ""):
                blocked.append(request.url)

        context.on("requestfailed", record)
    return context


@asynccontextmanager
async def open_browser(settings: Settings) -> AsyncIterator[Browser]:
    async with async_playwright() as playwright:
        browser = await launch_browser(playwright, headless=settings.apply_headless)
        try:
            yield browser
        finally:
            await browser.close()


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
) -> AsyncIterator[ApplySession]:
    """A context of its own for one application, closed with its trace saved on the way out.

    The trace is kept whether or not the attempt worked: a "submitted" the company never
    received is exactly when it's wanted.
    """
    artifacts = artifacts_for(artifacts_dir, application_id)
    artifacts.mkdir(parents=True, exist_ok=True)
    blocked: list[str] = []
    context = await new_context(browser, blocked=blocked)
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


async def no_pause() -> None:
    pass
