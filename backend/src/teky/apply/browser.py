import asyncio
import contextlib
import ipaddress
import os
import random
import re
import uuid
from collections.abc import AsyncIterator, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit

import structlog
from playwright.async_api import (
    Browser,
    BrowserContext,
    Page,
    Playwright,
    ProxySettings,
    Request,
    Route,
    async_playwright,
)
from playwright.async_api import Error as PlaywrightError

from teky import http
from teky.apply.proxy import PublicOnlyProxy
from teky.config import Settings
from teky.http import (
    BLOCKED_DOMAINS,
    BLOCKED_IN_ANY_COUNTRY,
    PublicOnlyBackend,
    is_blocked_host,
    is_public_address,
)
from teky.observability.metrics import BLOCKED_HOSTS

log = structlog.get_logger()

ACTION_TIMEOUT_MS = 15_000
NAVIGATION_TIMEOUT_MS = 45_000
# The errors Chromium reports for the two ways _Guard aborts a request.
_BLOCKED_ABORT = ("blockedbyclient", "net::ERR_BLOCKED_BY_CLIENT")
_PRIVATE_ABORT = ("addressunreachable", "net::ERR_ADDRESS_UNREACHABLE")
GUARD_ABORTS = frozenset({_BLOCKED_ABORT[1], _PRIVATE_ABORT[1]})
PRIVATE_REDIRECT = "the site redirected to a private network address"
UNCHECKED_REDIRECT = "a redirect could not be checked"
_CANCEL_SETTLE_S = 5


class PrivateRedirect(Exception):
    """The guard stopped the session; `unchecked` when a hop's address could not be read."""

    def __init__(self, hosts: Sequence[str] = (), *, unchecked: bool = False) -> None:
        super().__init__(UNCHECKED_REDIRECT if unchecked else PRIVATE_REDIRECT)
        self.hosts = list(hosts)
        self.unchecked = unchecked


def resolver_rules() -> str:
    # Chromium follows redirects without consulting Playwright's routes, so a redirect to a
    # blocked platform would slip past them. A context's proxy refuses that hop; failing the
    # DNS lookup stops it in a browser without one, like the Google sign-in window.
    patterns = [p for domain in sorted(BLOCKED_DOMAINS) for p in (domain, f"*.{domain}")]
    patterns += [
        p for brand in sorted(BLOCKED_IN_ANY_COUNTRY) for p in (f"{brand}.*", f"*.{brand}.*")
    ]
    return ", ".join(f"MAP {pattern} ~NOTFOUND" for pattern in patterns)


def _without_query(url: str) -> str:
    # Query strings on these platforms can carry search terms, names or tracking ids.
    return urlsplit(url)._replace(query="", fragment="").geturl()


WINDOW = {"left": 40, "top": 40, "width": 1300, "height": 1000}
# WebRTC sends UDP straight to any address a page names, and no proxy carries UDP. The headless
# shell and full Chrome take the same policy under different switches. QUIC is UDP as well.
PROXIED_ONLY_ARGS = (
    "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
    "--webrtc-ip-handling-policy=disable_non_proxied_udp",
    "--disable-quic",
)


async def launch_browser(playwright: Playwright, *, headless: bool = True) -> Browser:
    args = [f"--host-resolver-rules={resolver_rules()}", *PROXIED_ONLY_ARGS]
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
        # WINDOW alone can run past a small or scaled screen, under the taskbar; maximized, it
        # fits whichever screen it's on.
        await cdp.send(
            "Browser.setWindowBounds",
            {"windowId": window["windowId"], "bounds": {"windowState": "maximized"}},
        )
    finally:
        await cdp.detach()
    await page.bring_to_front()


# Outlines the fields Teky couldn't fill and lists them in a notice over the page, so the user
# finishing the form sees what's still theirs to do. The outline is a style rule on the field's
# own selector, which holds when the page redraws the field.
_UNFILLED_JS = """([keys, lines]) => {
  const valid = keys.filter((key) => {
    try { document.querySelector(key); return true; } catch (e) { return false; }
  });
  const style = document.createElement("style");
  const outline = "outline: 3px solid #d93025 !important; outline-offset: 2px !important";
  style.textContent = valid.length ? `${valid.join(", ")} { ${outline} }` : "";
  document.head.append(style);
  const notice = document.createElement("div");
  notice.id = "teky-unfilled";
  notice.setAttribute("role", "alert");
  notice.style.cssText =
    "position:fixed;top:12px;left:50%;transform:translateX(-50%);z-index:2147483647;" +
    "width:min(640px,calc(100vw - 32px));max-height:40vh;overflow:auto;box-sizing:border-box;" +
    "padding:10px 40px 10px 14px;border:2px solid #d93025;border-radius:8px;" +
    "background:#fff4f4;color:#5f1412;font:14px/1.4 system-ui,sans-serif;" +
    "box-shadow:0 4px 16px rgba(0,0,0,.2)";
  const title = document.createElement("strong");
  title.textContent =
    "Teky couldn't fill these in. Check them before you submit; " +
    "the ones on this page are outlined in red.";
  const list = document.createElement("ul");
  list.style.cssText = "margin:6px 0 0;padding-left:18px";
  for (const line of lines) {
    const item = document.createElement("li");
    item.textContent = line;
    list.append(item);
  }
  const close = document.createElement("button");
  close.type = "button";
  close.textContent = "\\u00d7";
  close.setAttribute("aria-label", "Dismiss");
  close.style.cssText =
    "position:absolute;top:4px;right:8px;border:0;background:none;color:inherit;" +
    "font-size:20px;cursor:pointer";
  close.addEventListener("click", () => notice.remove());
  notice.append(title, list, close);
  document.body.append(notice);
}"""


async def mark_unfilled(page: Page, keys: Sequence[str], lines: Sequence[str]) -> None:
    """Point out, in the window itself, what the user has left to fill in."""
    await page.evaluate(_UNFILLED_JS, [list(keys), list(lines)])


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
    PublicOnlyBackend stops the HTTP client. The context's proxy (proxy.py) is what pins the
    address and stops what routes never see; this gives the requests they do see a clear error.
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
            await route.abort(_BLOCKED_ABORT[0])
        elif host and not await self._is_public(host, urlsplit(url).port or 443):
            log.warning("apply.private_request", host=host, url=_without_query(url))
            await route.abort(_PRIVATE_ABORT[0])
        else:
            await route.fallback()

    async def redirect(
        self, context: BrowserContext, request: Request, redirects: "PrivateRedirects"
    ) -> None:
        """Close every page in the context once a redirect hop goes to a private address, or
        to one that can't be checked.

        Routes never see a hop, so this runs from the request event; the hop itself never gets
        past the context's proxy. Blocked platforms are left to the proxy.
        """
        url = request.url
        host = (urlsplit(url).hostname or "").lower().rstrip(".")
        if not host or is_blocked_host(host):
            return
        try:
            if await self._is_public(host, urlsplit(url).port or 443):
                return
        except Exception:
            # Unknown is treated as private: a hop that can't be read must not carry on.
            log.warning("apply.redirect_check_failed", host=host, exc_info=True)
            redirects.unchecked.append(host)
        else:
            log.warning("apply.private_request", host=host, url=_without_query(url), redirect=True)
            redirects.hosts.append(host)
        # All of them, since the hop may be in a popup and the frame may not be readable.
        for page in context.pages:
            with contextlib.suppress(PlaywrightError):
                await page.close()

    async def _is_public(self, host: str, port: int) -> bool:
        if host in self.allowed_hosts:
            return True
        if host == "localhost" or host.endswith(".localhost"):
            # Chromium sends these to loopback itself, whatever the system resolver says.
            return False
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


class PrivateRedirects:
    """Redirect hops to private addresses seen in one context, and the checks still running."""

    def __init__(self) -> None:
        self.hosts: list[str] = []
        self.unchecked: list[str] = []
        # Once a private hop is found, a cleanup failure must not replace the stop.
        self.stopped = False
        self._pending: dict[asyncio.Task[None], str] = {}

    def watch(self, guard: _Guard, context: BrowserContext, request: Request) -> None:
        if request.redirected_from is None:
            return
        host = (urlsplit(request.url).hostname or "").lower().rstrip(".")
        task = asyncio.create_task(guard.redirect(context, request, self))
        # Held until done, or the loop could drop the task before it closes the page.
        self._pending[task] = host
        task.add_done_callback(self._done)

    def _done(self, task: asyncio.Task[None]) -> None:
        host = self._pending.pop(task, "")
        # Read here so a check that finished before settle() is not left unretrieved either.
        if not task.cancelled() and (exc := task.exception()) is not None:
            log.warning("apply.redirect_check_failed", host=host, exc_info=exc)
            if host not in self.hosts and host not in self.unchecked:
                self.unchecked.append(host)

    def pending_hosts(self) -> list[str]:
        return sorted(set(self._pending.values()))

    async def settle(self) -> bool:
        """Wait for the checks in flight; whether any hop went private or couldn't be checked."""
        if self._pending:
            # Not gather: a cancel here would cancel the checks too, before they record a hop.
            await asyncio.wait(list(self._pending))
        return bool(self.hosts or self.unchecked)

    def stop(self) -> PrivateRedirect:
        return PrivateRedirect(self.hosts or self.unchecked, unchecked=not self.hosts)


async def new_context(
    browser: Browser,
    *,
    blocked: list[str] | None = None,
    private: PrivateRedirects | None = None,
    allowed_hosts: frozenset[str] = frozenset(),
    shown: bool = False,
) -> BrowserContext:
    """A fresh context that won't talk to the blocked platforms or to private addresses: all
    of its traffic goes through a proxy of its own, closed with it.

    A page's request to a blocked platform, whether the route or the proxy stopped it, is
    appended to `blocked` when that's given. A WebSocket, beacon or Chromium's own fetch the
    proxy refuses fires no `requestfailed`, so only the metric and log record it.
    `allowed_hosts` are private hosts let through.
    A `shown` context is for a window on the user's screen: its pages take the window's own
    size. A fixed one taller than the window leaves the bottom of the page where no scrolling
    reaches it.
    """
    proxy = PublicOnlyProxy(PublicOnlyBackend(allowed_hosts=allowed_hosts))
    # Chromium sends loopback and link-local addresses (cloud metadata among them) past a
    # proxy unless told not to.
    through = ProxySettings(server=await proxy.start(), bypass="<-loopback>")
    try:
        # Service workers can fetch past context routes, so they're switched off.
        context = await browser.new_context(
            service_workers="block",
            accept_downloads=False,
            viewport=None if shown else {"width": 1280, "height": 900},
            no_viewport=shown,
            # Twice the pixels, so the prepared form's screenshot stays legible zoomed in on review.
            device_scale_factor=None if shown else 2,
            proxy=through,
        )
    except BaseException:
        proxy.close()
        raise
    context.on("close", lambda _: proxy.close())
    context.set_default_timeout(ACTION_TIMEOUT_MS)
    context.set_default_navigation_timeout(NAVIGATION_TIMEOUT_MS)
    guard = _Guard(allowed_hosts)
    await context.route("**/*", guard)
    if private is not None:
        context.on("request", lambda request: private.watch(guard, context, request))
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


# What keeps something typed in an untraced() block in one of the page's inputs, or "": a
# password left in a sign-in box that didn't take it, or an emailed code split over boxes.
# Boxes no one can see any more (an emailed code's, once the page has moved on) are emptied
# instead, without an event, so the page's own state never hears of it: only boxes next to each
# other that spell a secret exactly, never a hidden field or a tick box, and only when that
# leaves none of it behind. A secret written into a box's markup (its value attribute, or a
# textarea's text), which a trace records too, keeps it off.
_SHOWS_JS = """(secrets) => {
  const inputs = [...document.querySelectorAll("input, textarea")];
  const holds = (texts) => secrets.some((s) => texts.join("").includes(s));
  if (holds(inputs.map((el) => el.defaultValue))) return "markup";
  if (!holds(inputs.map((el) => el.value))) return "";
  const typed = new Set(["", "text", "tel", "number", "password", "email", "search"]);
  const gone = (el) => (el.tagName === "TEXTAREA" || typed.has(el.type)) && el.value
    && !el.checkVisibility({visibilityProperty: true});
  const spelled = new Set();
  for (let i = 0; i < inputs.length; i++) {
    let text = "";
    for (let j = i; j < inputs.length && gone(inputs[j]); j++) {
      text += inputs[j].value;
      if (secrets.includes(text)) inputs.slice(i, j + 1).forEach((el) => spelled.add(el));
      if (!secrets.some((s) => s.startsWith(text))) break;
    }
  }
  if (holds(inputs.filter((el) => !spelled.has(el)).map((el) => el.value))) return "box";
  for (const el of spelled) el.value = "";
  return "";
}"""


_RESUME_CHECK_S = 10.0


@dataclass
class _Trace:
    """A session's Playwright trace, recorded in parts around what must stay out of it."""

    context: BrowserContext
    stem: Path
    parts: list[Path] = field(default_factory=list)
    recording: bool = False
    depth: int = 0
    secrets: list[str] = field(default_factory=list)
    shots: int = 0

    async def pause(self) -> None:
        if self.recording:
            part = f"-{len(self.parts) + 1}" if self.parts else ""
            path = self.stem.with_name(f"{self.stem.name}{part}.zip")
            await self.context.tracing.stop(path=path)
            self.parts.append(path)
            self.recording = False

    async def resume(self, page: Page) -> None:
        # A trace part starts with a snapshot of the page as it is, inputs and all.
        if self.recording or page.is_closed():
            return
        try:
            # A page stuck mid-navigation never answers; it stays out of the trace too.
            async with asyncio.timeout(_RESUME_CHECK_S):
                # A code typed into an embedded form sits in a frame the page's own evaluate
                # never sees.
                for frame in page.frames:
                    try:
                        shows = await frame.evaluate(_SHOWS_JS, self.secrets)
                    except PlaywrightError:
                        # A frame gone since the list was taken (an ad, a chat) can't hold it.
                        if frame.is_detached():
                            continue
                        raise
                    if shows:
                        log.info("apply.trace_left_off", held_in=shows)
                        return
        except (PlaywrightError, TimeoutError):
            return
        await self.start()

    async def start(self) -> None:
        # A new trace rather than a new chunk of the old one: a chunk still carries the
        # network requests made while it was paused, sign-in POST bodies included.
        await self.context.tracing.start(screenshots=True, snapshots=True)
        self.recording = True


_TRACES: dict[int, _Trace] = {}


@asynccontextmanager
async def untraced(page: Page, *secrets: str) -> AsyncIterator[None]:
    """Keeps a block out of the session's trace: a password typed in, an emailed code, and
    the requests that carry them. Tracing picks up again afterwards only once none of
    `secrets` is left in the page's inputs."""
    trace = _TRACES.get(id(page.context))
    if trace is None:
        yield
        return
    trace.secrets += [s for s in secrets if s]
    await trace.pause()
    trace.depth += 1
    try:
        yield
    finally:
        trace.depth -= 1
        if trace.depth == 0:
            await trace.resume(page)


async def retrace(page: Page) -> None:
    """Picks the trace back up if it was left off only for what's no longer in the page."""
    trace = _TRACES.get(id(page.context))
    if trace is not None and trace.depth == 0:
        await trace.resume(page)


async def masked_screenshot(page: Page, name: str) -> Path | None:
    """A screenshot for a step whose trace is off, with every input blacked out so nothing typed
    into one shows. Kept beside the trace, only when the session is traced at all."""
    trace = _TRACES.get(id(page.context))
    if trace is None or page.is_closed():
        return None
    trace.shots += 1
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "page"
    run = trace.stem.name.removeprefix("trace-")
    path = trace.stem.with_name(f"masked-{run}-{trace.shots:02d}-{slug}.png")
    try:
        async with asyncio.timeout(_RESUME_CHECK_S):
            # Embedded forms keep their inputs in frames of their own.
            masks = [frame.locator("input, textarea") for frame in page.frames]
            await page.screenshot(path=path, full_page=True, mask=masks)
    except (PlaywrightError, TimeoutError):
        return None
    return path


@dataclass
class ApplySession:
    """One application's browser context and page, and where its evidence goes."""

    context: BrowserContext
    page: Page
    artifacts: Path
    blocked: list[str] = field(default_factory=list)
    screenshots: list[Path] = field(default_factory=list)
    # The trace's parts, in order; empty when the session isn't traced.
    traces: list[Path] = field(default_factory=list)

    async def screenshot(self, name: str) -> Path:
        slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "page"
        path = self.artifacts / f"{len(self.screenshots) + 1:02d}-{slug}.png"
        await self.page.screenshot(path=path, full_page=True)
        self.screenshots.append(path)
        return path

    def untraced(self, *secrets: str) -> AbstractAsyncContextManager[None]:
        return untraced(self.page, *secrets)

    async def retrace(self) -> None:
        await retrace(self.page)


async def _context_ids(browser: Browser) -> set[str]:
    root = await browser.new_browser_cdp_session()
    try:
        return set((await root.send("Target.getBrowserContexts"))["browserContextIds"])
    finally:
        await root.detach()


async def _page_behind(browser: Browser, context: BrowserContext, known: set[str]) -> Page:
    """A page in a new window that leaves the keyboard where it was. A window that takes it,
    then goes out of sight while Teky fills it in, gets whatever the user types elsewhere in
    the meantime, and a click on its taskbar button minimizes it."""
    [context_id] = await _context_ids(browser) - known
    root = await browser.new_browser_cdp_session()
    try:
        async with context.expect_page() as opened:
            await root.send(
                "Target.createTarget",
                {
                    "url": "about:blank",
                    "browserContextId": context_id,
                    "newWindow": True,
                    "background": True,
                },
            )
        return await opened.value
    finally:
        await root.detach()


@asynccontextmanager
async def _stop_on_private(private: PrivateRedirects) -> AsyncIterator[None]:
    """Turn a private hop seen during the body into the stop, whichever way the body ends."""
    try:
        try:
            yield
        except Exception as exc:
            # The page closing under a fill surfaces as one plain cause, not a closed target.
            if await private.settle():
                private.stopped = True
                raise private.stop() from exc
            raise
        if await private.settle():
            private.stopped = True
            raise private.stop()
    except asyncio.CancelledError as exc:
        # A cancel must not hide a private hop from the submit's confirmed check; the same
        # cancel still propagates, the worker and the timeout both need it.
        # Bounded, since after the backstop's cancel nothing else stops a hung lookup.
        with contextlib.suppress(asyncio.CancelledError, TimeoutError):
            async with asyncio.timeout(_CANCEL_SETTLE_S):
                await private.settle()
        if private.hosts or private.unchecked:
            private.stopped = True
            chained = redirect_stop(exc)
            # A real private hop replaces an unchecked stop already on the chain.
            if chained is None or (chained.unchecked and private.hosts):
                exc.__cause__ = private.stop()
                # Keep the body's own error in printed tracebacks too.
                exc.__suppress_context__ = False
        if pending := private.pending_hosts():
            # Nothing stops the run for these: a confirmed submit stays submitted.
            log.warning("apply.redirect_check_unresolved", hosts=pending)
        raise


@asynccontextmanager
async def application_session(
    browser: Browser,
    artifacts_dir: Path,
    application_id: uuid.UUID | str,
    *,
    trace: bool = True,
    kind: str = "run",
    allowed_hosts: frozenset[str] = frozenset(),
    shown: bool = False,
) -> AsyncIterator[ApplySession]:
    """A context of its own for one application, closed with its trace saved on the way out.

    The trace is kept whether or not the attempt worked: a "submitted" the company never
    received is exactly when it's wanted. Each run's is its own, named by `kind` and the time.
    `shown` is for a window the user finishes it in (see new_context).
    """
    artifacts = artifacts_for(artifacts_dir, application_id)
    artifacts.mkdir(parents=True, exist_ok=True)
    blocked: list[str] = []
    private = PrivateRedirects()
    known = await _context_ids(browser) if shown else set()
    context = await new_context(
        browser, blocked=blocked, private=private, allowed_hosts=allowed_hosts, shown=shown
    )
    recorder: _Trace | None = None
    try:
        if trace:
            stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
            recorder = _Trace(context, artifacts / f"trace-{kind}-{stamp}")
            await recorder.start()
            _TRACES[id(context)] = recorder
        session = ApplySession(
            context,
            await (_page_behind(browser, context, known) if shown else context.new_page()),
            artifacts,
            blocked,
            traces=recorder.parts if recorder else [],
        )
        try:
            async with _stop_on_private(private):
                yield session
        finally:
            if recorder is not None:
                _TRACES.pop(id(context), None)
                try:
                    await recorder.pause()
                except Exception:
                    if not private.stopped:
                        raise
                    log.warning("apply.session_close_failed", exc_info=True)
    finally:
        try:
            await context.close()
        except Exception:
            if not private.stopped:
                raise
            log.warning("apply.session_close_failed", exc_info=True)
        if blocked:
            log.warning("apply.blocked_during_session", urls=[_without_query(u) for u in blocked])


def redirect_stop(exc: BaseException) -> PrivateRedirect | None:
    """The guard's stop in the exception's cause or context chain; a real private hop wins
    over one that could not be checked."""
    seen: set[int] = set()
    todo: list[BaseException | None] = [exc]
    found: PrivateRedirect | None = None
    while todo:
        err = todo.pop()
        if err is None or id(err) in seen:
            continue
        seen.add(id(err))
        if isinstance(err, PrivateRedirect):
            if not err.unchecked:
                return err
            found = found or err
        todo += [err.__cause__, err.__context__]
    return found


def private_redirect_in(exc: BaseException) -> bool:
    """Whether a guard stop sits anywhere in the exception's cause or context chain."""
    return redirect_stop(exc) is not None


async def pause(low: float = 0.2, high: float = 0.7) -> None:
    """A short, uneven gap between actions, the way a person moves from field to field."""
    await asyncio.sleep(random.uniform(low, high))
