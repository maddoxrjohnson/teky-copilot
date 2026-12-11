import asyncio
import contextlib
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, NamedTuple, cast
from urllib.parse import urlsplit

from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Frame, Locator, Mouse, Page

from teky.apply.adapters.base import CAPTCHA_AFTER_SUBMIT, EmailCheck, FillReport, SubmitResult
from teky.apply.adapters.boards import GreenhouseAdapter
from teky.apply.adapters.generic import CLOSED_POSTING, GenericAdapter
from teky.apply.entries import Job, School
from teky.apply.escalation import read_signals
from teky.apply.form import FormField
from teky.apply.sheet import Answer, Documents

# What a company page that embeds a Greenhouse board carries before the iframe is drawn.
_EMBED_FRAME = 'iframe[src*="greenhouse.io"]'
_EMBED_MARKERS = f"#grnhse_app, {_EMBED_FRAME}"
# What a site builder's Embed block makes of a pasted snippet: an iframe with no src.
_WRAPPER_URL = "about:srcdoc"


class _FrameMouse:
    """Clicks at a spot in a frame, which Page.mouse wants in the window's coordinates."""

    def __init__(self, frame: Frame) -> None:
        self._frame = frame

    async def click(self, x: float, y: float) -> None:
        box = await (await self._frame.frame_element()).bounding_box()
        if box is not None:
            await self._frame.page.mouse.click(box["x"] + x, box["y"] + y)


class _FramePage:
    """The part of Page the adapters use, answered from one child frame: what is found and
    typed goes to the frame, what only a page has (keys, the browser context, screenshots) to
    the page it sits in."""

    def __init__(self, frame: Frame) -> None:
        self._frame = frame

    def __getattr__(self, name: str) -> Any:
        return getattr(self._frame, name)

    @property
    def keyboard(self) -> Any:
        return self._frame.page.keyboard

    @property
    def mouse(self) -> Mouse:
        return cast(Mouse, _FrameMouse(self._frame))

    @property
    def context(self) -> Any:
        return self._frame.page.context

    @property
    def frames(self) -> list[Frame]:
        return self._frame.page.frames

    def is_closed(self) -> bool:
        return self._frame.page.is_closed()

    async def screenshot(self, **options: Any) -> bytes:
        return await self._frame.page.screenshot(**options)


class _Framed(NamedTuple):
    inner: GreenhouseAdapter
    page: Page


@dataclass
class FramedAdapter(GenericAdapter):
    """A company's careers page that embeds a Greenhouse application in an iframe. The form
    is read and filled inside the frame, which is never opened as a page of its own; any other
    page is handled as the generic adapter does."""

    _frame: Frame | None = field(default=None, init=False, repr=False)
    # Handed to each inner adapter, as one is made for every call.
    _resume: tuple[Sequence[Job], Sequence[School]] = field(
        default=((), ()), init=False, repr=False
    )

    async def open(self, page: Page, url: str) -> None:
        await super().open(page, url)
        self._frame = None
        # Without a sign of an embed, a plain page doesn't wait for a frame it won't get.
        if not await self._embed_hosts(page):
            return
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.form_timeout_ms / 1000
        while True:
            self._frame = await self._find(page)
            if self._frame is not None or loop.time() >= deadline:
                return
            await asyncio.sleep(0.25)

    def _hosts(self, page: Page) -> list[Frame]:
        """Frames that may hold the embed: the page itself and the srcdoc wrappers directly
        under it. Any other frame, a third-party widget's say, is never a host."""
        main = page.main_frame
        return [main] + [f for f in page.frames if f.parent_frame == main and f.url == _WRAPPER_URL]

    async def _embed_hosts(self, page: Page) -> list[Frame]:
        found = []
        for host in self._hosts(page):
            with contextlib.suppress(PlaywrightError):
                if await host.locator(_EMBED_MARKERS).count():
                    found.append(host)
        return found

    async def _drawn(self, page: Page) -> None:
        # The top document's signs miss an embed inside a wrapper, which would wait out the
        # whole timeout.
        waiting = asyncio.ensure_future(super()._drawn(page))
        try:
            while not waiting.done() and not await self._embed_hosts(page):
                await asyncio.wait({waiting}, timeout=0.25)
        finally:
            if not waiting.done():
                waiting.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await waiting

    async def _follow_apply(self, page: Page) -> None:
        # The form is already on this page in its frame; an Apply link here would open the
        # embed as a page of its own. An empty #grnhse_app is the page waiting for its own
        # Apply button to draw the frame.
        # Some pages mount the embed a moment after load, so give the frame a little time first.
        for host in self._hosts(page):
            with contextlib.suppress(PlaywrightError):
                if await host.locator("#grnhse_app").count():
                    await host.locator(_EMBED_FRAME).first.wait_for(state="attached", timeout=2000)
        for host in self._hosts(page):
            with contextlib.suppress(PlaywrightError):
                if await host.locator(_EMBED_FRAME).count() and await self._embed_is_shown(host):
                    return
        await super()._follow_apply(page)

    async def _embed_is_shown(self, host: Frame) -> bool:
        # A frame inside a hidden tab or accordion is attached but unreadable until the page's
        # own Apply button reveals it. checkVisibility, not is_visible: a displayed frame that
        # is still 0 high is not hidden. A wrapper can be the hidden one.
        # An ancestor with overflow hidden and no height or width clips a displayed frame to
        # nothing; Chromium doesn't render such a cross-origin frame, so clicks in it hang.
        # Only its containing block clips an out-of-flow frame: for a fixed one that is only an
        # ancestor with a transform, filter or the like.
        check = """el => el.checkVisibility({visibilityProperty: true}) && !(() => {
            const holdsFixed = (s) =>
                [s.transform, s.filter, s.perspective, s.backdropFilter].some(
                    (v) => v && v !== 'none'
                ) ||
                /transform|filter|perspective/.test(s.willChange) ||
                /paint|layout|strict|content/.test(s.contain);
            let pos = getComputedStyle(el).position;
            for (let a = el.parentElement; a; a = a.parentElement) {
                const style = getComputedStyle(a);
                const fixedBlock = holdsFixed(style);
                if (pos === 'fixed' && !fixedBlock) continue;
                if (pos === 'absolute' && !fixedBlock && style.position === 'static') continue;
                const clips = style.overflowX !== 'visible' || style.overflowY !== 'visible';
                if (clips && (!a.clientHeight || !a.clientWidth)) return true;
                pos = style.position;
            }
            return false;
        })()"""
        try:
            if host.parent_frame is not None and not await (await host.frame_element()).evaluate(
                check
            ):
                return False
            return bool(await host.locator(_EMBED_FRAME).first.evaluate(check))
        except PlaywrightError:
            return True

    async def _may_follow(self, control: Locator) -> bool:
        # A link to the posting on Greenhouse's own board is followed; only the embed is not.
        href = await control.evaluate("el => el.href || ''")
        return not (
            href and GreenhouseAdapter.matches(href) and urlsplit(href).path.startswith("/embed/")
        )

    def _signs_of_a_form(self, page: Page) -> Locator:
        return super()._signs_of_a_form(page).or_(page.locator(_EMBED_FRAME))

    async def _find(self, page: Page) -> Frame | None:
        """A frame of the page that Greenhouse serves and that holds its form, or says the
        posting is closed. The host is the frame's own, not what the page's markup claims."""
        hosts = self._hosts(page)
        for frame in page.frames:
            if frame.parent_frame not in hosts or not GreenhouseAdapter.matches(frame.url):
                continue
            try:
                if await frame.locator(GreenhouseAdapter.form_selector or "form").count():
                    return frame
                text = await frame.evaluate("() => document.body?.innerText ?? ''")
            except PlaywrightError:
                continue
            if CLOSED_POSTING.search(text):
                return frame
        return None

    async def _framed(self, page: Page) -> _Framed | None:
        if self._frame is None or self._frame.is_detached():
            self._frame = await self._find(page)
        if self._frame is None:
            return None
        inner = GreenhouseAdapter(pace=self.pace, submit_timeout_s=self.submit_timeout_s)
        inner.use_resume(*self._resume)
        return _Framed(inner, cast(Page, _FramePage(self._frame)))

    async def fields(self, page: Page) -> list[FormField]:
        if framed := await self._framed(page):
            return await framed.inner.fields(framed.page)
        return await super().fields(page)

    async def new_fields(self, page: Page, known: Collection[str]) -> list[FormField]:
        if framed := await self._framed(page):
            return await framed.inner.new_fields(framed.page, known)
        return await super().new_fields(page, known)

    async def fill(
        self,
        page: Page,
        answers: Sequence[Answer],
        files: Documents,
        *,
        fields: Sequence[FormField] | None = None,
        exact: bool = False,
    ) -> FillReport:
        if framed := await self._framed(page):
            return await framed.inner.fill(framed.page, answers, files, fields=fields, exact=exact)
        return await super().fill(page, answers, files, fields=fields, exact=exact)

    async def upload_shown(self, page: Page, field: FormField, filename: str) -> bool:
        if framed := await self._framed(page):
            return await framed.inner.upload_shown(framed.page, field, filename)
        return await super().upload_shown(page, field, filename)

    def use_resume(self, jobs: Sequence[Job], schools: Sequence[School]) -> None:
        self._resume = (jobs, schools)

    async def add_entries(self, page: Page, wanted: Mapping[str, int]) -> list[str]:
        if framed := await self._framed(page):
            return await framed.inner.add_entries(framed.page, wanted)
        return await super().add_entries(page, wanted)

    async def next_step(self, page: Page) -> bool:
        if framed := await self._framed(page):
            return await framed.inner.next_step(framed.page)
        return await super().next_step(page)

    async def email_check(self, page: Page) -> EmailCheck | None:
        if framed := await self._framed(page):
            return await framed.inner.email_check(framed.page)
        return await super().email_check(page)

    async def code_requested(self, page: Page) -> bool:
        if framed := await self._framed(page):
            return await framed.inner.code_requested(framed.page)
        return await super().code_requested(page)

    async def enter_code(self, page: Page, code: str) -> None:
        if framed := await self._framed(page):
            await framed.inner.enter_code(framed.page, code)
            return
        await super().enter_code(page, code)

    async def detect_blockers(self, page: Page) -> list[str]:
        framed = await self._framed(page)
        if framed is None:
            return await super().detect_blockers(page)
        # The company page's CAPTCHA counts as much as the frame's. Its sign-in doesn't: a
        # site's "Sign In" link around a page whose fields are all in the frame reads as a
        # login wall, and a form that really wants a login says so inside the frame.
        blockers = await self._common_blockers(page, await read_signals(page))
        blockers += [
            b for b in await framed.inner.detect_blockers(framed.page) if b not in blockers
        ]
        return blockers

    async def _closed(self, page: Page) -> bool:
        # A company page may answer 404 yet still draw a working frame; the frame says whether
        # the posting is closed.
        return False if await self._framed(page) else await super()._closed(page)

    async def _form_shown(self, page: Page) -> bool:
        return bool(await self._framed(page)) or await super()._form_shown(page)

    async def confirmed(self, page: Page) -> bool:
        # The page around a form that is still there says nothing about it. Once the frame is
        # gone, the page may have moved on to a thank-you of its own.
        if framed := await self._framed(page):
            return await framed.inner.confirmed(framed.page)
        return await super().confirmed(page)

    async def submit(self, page: Page, *, after_code: bool = False) -> SubmitResult:
        framed = await self._framed(page)
        if framed is None:
            return await super().submit(page, after_code=after_code)
        outer_before = page.url
        result = await framed.inner.submit(framed.page, after_code=after_code)
        if result.confirmed or not result.clicked:
            return result
        # A page still moving on after a redirect is read as not confirmed.
        with contextlib.suppress(PlaywrightError):
            if await self.confirmed(page):
                return SubmitResult(
                    confirmed=True,
                    confirmation_text=await self._confirmation_text(page),
                    url=page.url,
                )
        if result.blocker is None:
            # A CAPTCHA can come up on the company's page rather than in the form.
            with contextlib.suppress(PlaywrightError):
                if (await read_signals(page)).captcha:
                    held = (
                        result.form_held
                        and page.url == outer_before
                        and await self._framed(page) is not None
                    )
                    return result.model_copy(
                        update={"blocker": CAPTCHA_AFTER_SUBMIT, "form_held": held}
                    )
        return result
