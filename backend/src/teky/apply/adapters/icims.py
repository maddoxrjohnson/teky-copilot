import contextlib
import re
from dataclasses import dataclass
from typing import ClassVar
from urllib.parse import urlsplit

from playwright.async_api import Error as PlaywrightError
from playwright.async_api import FrameLocator, Locator, Page

from teky.apply.adapters.base import POSTING_CLOSED, SubmitResult, host
from teky.apply.adapters.generic import CLOSED_POSTING, GenericAdapter
from teky.apply.escalation import read_signals
from teky.apply.form import FormField

ICIMS_SIGN_IN = (
    "iCIMS asks for a sign-in or a new account before its form, which Teky doesn't make; "
    "finish this one in your own browser"
)
_FRAME = "iframe#icims_content_iframe"
_APPLY = "a.iCIMS_ApplyOnlineButton"
_JOB_PATH = re.compile(r"/jobs/\d+/[^/?#]+/job$")
_GONE = frozenset({404, 410})
_STATUS_JS = "() => performance.getEntriesByType('navigation')[0]?.responseStatus ?? 0"


def _job_page(url: str) -> str | None:
    """The job's own page, whichever step of iCIMS the link was saved at. The frame writes its
    address into the window's, so a link saved after Apply ends in `mode=apply` or `/login`."""
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not _JOB_PATH.fullmatch(parts.path):
        return None
    return f"{parts.scheme}://{parts.netloc}{parts.path}"


@dataclass
class IcimsAdapter(GenericAdapter):
    """iCIMS careers sites (`<tenant>.icims.com`). The posting is drawn in a frame, and its
    Apply leads to iCIMS's sign-in, which the sites' robots.txt keeps automated clients out
    of. So Teky never clicks Apply here and leaves the application to a person."""

    name: ClassVar[str] = "icims"

    @classmethod
    def matches(cls, url: str) -> bool:
        return host(url).endswith(".icims.com")

    def application_url(self, url: str) -> str:
        return _job_page(url) or url

    async def open(self, page: Page, url: str) -> None:
        job = _job_page(url)
        # A login, a search or anything else that isn't the job's page stays unopened.
        if job is None:
            return
        await self._goto(page, job)
        await page.wait_for_load_state("load")
        if await _status(page) in _GONE:
            return
        with contextlib.suppress(PlaywrightError):
            await page.locator(_FRAME).wait_for(state="attached", timeout=self.form_timeout_ms)
        # The frame's first document reloads itself with its size in the URL; only the one it
        # settles on is worth reading.
        frame = page.frame_locator(_FRAME)
        with contextlib.suppress(PlaywrightError):
            await (
                frame.locator(_APPLY)
                .or_(frame.get_by_text(CLOSED_POSTING))
                .first.wait_for(state="attached", timeout=self.form_timeout_ms)
            )
        with contextlib.suppress(PlaywrightError):
            element = await page.locator(_FRAME).element_handle(timeout=1000)
            if inner := await element.content_frame():
                await inner.wait_for_load_state("load", timeout=self.form_timeout_ms)

    async def fields(self, page: Page) -> list[FormField]:
        return []

    async def detect_blockers(self, page: Page) -> list[str]:
        signals = await read_signals(page)
        blockers = [f"{signals.captcha} challenge"] if signals.captcha else []
        blockers.append(POSTING_CLOSED if await self._gone(page) else ICIMS_SIGN_IN)
        return blockers

    async def submit(self, page: Page, *, after_code: bool = False) -> SubmitResult:
        return SubmitResult(confirmed=False, url=page.url, clicked=False, blocker=ICIMS_SIGN_IN)

    async def _gone(self, page: Page) -> bool:
        if await _status(page) in _GONE:
            return True
        bodies = [page.locator("body")]
        frame: FrameLocator | None = None
        if await page.locator(_FRAME).count():
            frame = page.frame_locator(_FRAME)
            bodies.append(frame.locator("body"))
        if await _count(page.locator(_APPLY)) or (frame and await _count(frame.locator(_APPLY))):
            return False
        return any([CLOSED_POSTING.search(await _text(body)) for body in bodies])


async def _status(page: Page) -> int:
    if not page.url.startswith(("http://", "https://")):
        return 0
    with contextlib.suppress(PlaywrightError):
        return int(await page.evaluate(_STATUS_JS))
    return 0


async def _count(locator: Locator) -> int:
    with contextlib.suppress(PlaywrightError):
        return await locator.count()
    return 0


async def _text(body: Locator) -> str:
    with contextlib.suppress(PlaywrightError):
        return await body.inner_text(timeout=5000)
    return ""
