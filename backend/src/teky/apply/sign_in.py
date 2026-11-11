"""The one sign-in a person does by hand: Google, which won't let an automated browser in by
itself. Its cookies then let Teky through "Continue with Google" on sites like IBM's."""

import asyncio
from urllib.parse import urlsplit

from playwright.async_api import Browser, BrowserContext, Cookie, Playwright

from teky.apply.browser import WINDOW, resolver_rules

GOOGLE_SIGN_IN_URL = (
    "https://accounts.google.com/ServiceLogin?continue=https://myaccount.google.com/"
)
SIGNED_IN_HOST = "myaccount.google.com"
SIGN_IN_WAIT_S = 600.0


def google_cookie(cookie: Cookie) -> bool:
    domain = cookie.get("domain", "").lstrip(".")
    return domain == "google.com" or domain.endswith(".google.com")


async def sign_in_window(playwright: Playwright) -> Browser:
    # Google turns the sign-in away when Chromium says it's being automated.
    return await playwright.chromium.launch(
        headless=False,
        ignore_default_args=["--enable-automation"],
        args=[
            f"--host-resolver-rules={resolver_rules()}",
            "--disable-blink-features=AutomationControlled",
            f"--window-position={WINDOW['left']},{WINDOW['top']}",
            f"--window-size={WINDOW['width']},{WINDOW['height']}",
        ],
    )


async def google_sign_in(context: BrowserContext, *, timeout_s: float) -> list[Cookie]:
    """Waits for the person to sign in to Google in a window; the cookies that keep them
    signed in, or none if they closed it or ran out of time."""
    page = await context.new_page()
    await page.goto(GOOGLE_SIGN_IN_URL)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    while loop.time() < deadline and not page.is_closed():
        if urlsplit(page.url).hostname == SIGNED_IN_HOST:
            return [c for c in await context.cookies() if google_cookie(c)]
        await asyncio.sleep(1)
    return []
