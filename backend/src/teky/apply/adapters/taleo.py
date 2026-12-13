import contextlib
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import ClassVar
from urllib.parse import parse_qs, urlsplit

from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Page

from teky.apply.adapters.base import GONE, POSTING_CLOSED, SubmitResult, host, status
from teky.apply.adapters.generic import GenericAdapter
from teky.apply.adapters.waiting import appears, until
from teky.apply.adapters.workday import Accounts, Login
from teky.apply.adapters.workday_sign_in import REGISTER_EVERY
from teky.apply.browser import untraced
from teky.apply.escalation import read_signals
from teky.apply.form import FormField
from teky.ats.base import HOST_LABEL
from teky.ats.taleo import RESERVED_SECTIONS, VENDOR_LABELS
from teky.domain.enums import AtsProvider

TALEO_ACCOUNT_START = "Taleo needs an account at "
TALEO_UNKNOWN_START = "Taleo's apply page at "
TALEO_KNOWN_START = "Taleo account at "
TALEO_MADE_START = "Taleo account made at "
TALEO_NOT_MADE_START = "Taleo didn't make the account at "
TALEO_UNCLEAR_START = "Taleo didn't say whether it made the account at "
TALEO_BOXES_START = "Taleo's registration at "
_FORM = "#dialogTemplate-dialogForm"
_SIGN_IN_NAME = f"{_FORM}-login-name1"
_CREATE_ACCOUNT = f"{_FORM}-login-register"
_USER_NAME = f"{_FORM}-userName"
_REGISTER = f"{_FORM}-defaultCmd"
# The registration's own boxes and its two buttons; anything else shown is a question Teky
# doesn't know.
_REGISTRATION_IDS = [
    f"{_FORM[1:]}-{name}"
    for name in ("userName", "password", "passwordConfirm", "email", "emailConfirm")
] + [f"{_FORM[1:]}-defaultCmd", f"{_FORM[1:]}-cancel"]
_OTHER_BOXES_JS = """(known) => [...document.querySelectorAll("input, select, textarea")].filter(
  (el) => el.type !== "hidden" && !known.includes(el.id)
    && el.checkVisibility({visibilityProperty: true})
).length"""
_REFUSAL = "#errorIAM, [role=alert]"
# One look at the page, so a refusal still loading (neither box drawn yet) never reads as made:
# the navigation's status once a finished page on the tenant's host has neither box, else 0.
_LANDED_JS = """([site, boxes]) => document.readyState === "complete"
  && location.hostname.toLowerCase() === site && !document.querySelector(boxes)
  ? performance.getEntriesByType("navigation")[0]?.responseStatus ?? 0 : 0"""
_SECTION_PATH = re.compile(r"^/careersection/([A-Za-z0-9_-]{1,64})/[A-Za-z]+\.ftl$")
_JOB = re.compile(r"[A-Za-z0-9._-]{1,64}")
_SIGN_IN_PATH = "/careersection/iam/accessmanagement/login.jsf"


def taleo_account(site: str) -> str:
    return (
        f"{TALEO_ACCOUNT_START}{site}; Teky doesn't make Taleo accounts yet, "
        "so finish this one in your own browser"
    )


def taleo_unknown(site: str) -> str:
    return (
        f"{TALEO_UNKNOWN_START}{site} didn't show its sign-in; finish this one in your own browser"
    )


def taleo_known(site: str, email: str) -> str:
    return (
        f"{TALEO_KNOWN_START}{site} already made; Teky can't sign in to Taleo yet, "
        f"so sign in as {email} in your own browser"
    )


def taleo_made(site: str, email: str) -> str:
    return (
        f"{TALEO_MADE_START}{site} (sign in as {email}); Teky can't fill Taleo's application "
        "pages yet, so finish this one in your own browser"
    )


def taleo_not_made(site: str, words: str) -> str:
    return f"{TALEO_NOT_MADE_START}{site}: {words}"


def taleo_unclear(site: str) -> str:
    return f"{TALEO_UNCLEAR_START}{site}; finish this one in your own browser"


def taleo_stopped(site: str) -> str:
    return (
        f"{TALEO_BOXES_START}{site} gave no clear answer before; check the account there, "
        "then Mark fixed in Settings > ATS accounts"
    )


def taleo_tried_today(site: str) -> str:
    return (
        f"{TALEO_BOXES_START}{site} was tried in the last day, and Teky tries once a day; "
        "finish this one in your own browser"
    )


def taleo_no_registration(site: str) -> str:
    return f"Taleo's registration page at {site} didn't open; finish this one in your own browser"


def taleo_unknown_boxes(site: str) -> str:
    return (
        f"{TALEO_BOXES_START}{site} asks for more than Teky knows how to give; "
        "finish this one in your own browser"
    )


def _tenant_host(url: str) -> str | None:
    parts = urlsplit(url)
    name = (parts.hostname or "").lower()
    label, _, rest = name.partition(".")
    if parts.scheme not in ("http", "https") or rest != "taleo.net":
        return None
    if not HOST_LABEL.match(label) or label in VENDOR_LABELS:
        return None
    return name if parts.path.lower().startswith("/careersection/") else None


def _apply_page(url: str) -> str | None:
    """The job's apply page, whatever Taleo page of it the link was saved at. A link that is
    only the sign-in carries the page it leads to, percent-encoded, in its query."""
    site = _tenant_host(url)
    if site is None:
        return None
    parts = urlsplit(url)
    if parts.path.lower() == _SIGN_IN_PATH.lower():
        target = parse_qs(parts.query).get("redirectionURI", [""])[0]
        if host(target) != site:
            return None
        parts = urlsplit(target)
    section = _SECTION_PATH.fullmatch(parts.path)
    job = parse_qs(parts.query).get("job", [""])[0]
    if not section or section[1].lower() in RESERVED_SECTIONS or not _JOB.fullmatch(job):
        return None
    return f"https://{site}/careersection/{section[1]}/jobapply.ftl?job={job}&lang=en"


@dataclass
class TaleoAdapter(GenericAdapter):
    """Taleo career sections (`<tenant>.taleo.net/careersection/<section>`). Applying needs an
    account on the tenant's own host. This opens the apply page and sees where Taleo sends it
    (the sign-in). With `accounts` it makes the tenant's account on the registration page and
    stops; without, it stops at the sign-in without typing or clicking."""

    name: ClassVar[str] = "taleo"
    accounts: Accounts | None = None
    _site: str | None = field(default=None, init=False, repr=False)
    # Where open() left off, when it did more than see the sign-in.
    _stop: str | None = field(default=None, init=False, repr=False)

    @classmethod
    def matches(cls, url: str) -> bool:
        return _tenant_host(url) is not None

    def application_url(self, url: str) -> str:
        return _apply_page(url) or url

    async def open(self, page: Page, url: str) -> None:
        self._site = _tenant_host(url)
        self._stop = None
        target = _apply_page(url)
        # A search page or a link with no job number stays unopened.
        if target is None:
            return
        response = await self._goto(page, target)
        if response is not None and response.status in GONE:
            return
        # Taleo answers with a script that moves the window to its sign-in; waiting for the
        # sign-in's own box outlasts that.
        try:
            await page.locator(_SIGN_IN_NAME).wait_for(
                state="attached", timeout=self.form_timeout_ms
            )
        except PlaywrightError:
            return
        if self.accounts is not None and self._site:
            self._stop = await self._register(page, self.accounts, self._site)

    async def _held_stop(self, accounts: Accounts, site: str) -> str | None:
        """Why a kept account rules out another registration, or None."""
        held = await accounts.held(site)
        if held is None:
            return None
        if held.known:
            return taleo_known(site, held.email)
        if held.reset_failed_at:
            return taleo_stopped(site)
        tried = held.register_tried_at
        if tried and datetime.now(UTC) - tried < REGISTER_EVERY:
            return taleo_tried_today(site)
        return None

    async def _registration_stop(self, page: Page, site: str) -> str | None:
        """Opens the registration page; why it can't be filled in, or None. Writes nothing."""
        if not await self._open_registration(page):
            return taleo_no_registration(site)
        if captcha := (await read_signals(page)).captcha:
            return f"{captcha} challenge"
        if await page.evaluate(_OTHER_BOXES_JS, _REGISTRATION_IDS):
            return taleo_unknown_boxes(site)
        return None

    async def _register(self, page: Page, accounts: Accounts, site: str) -> str:
        """Makes the tenant's account on its registration page, at most once a day, and says
        where it ended."""
        if stop := await self._held_stop(accounts, site):
            return stop
        if stop := await self._registration_stop(page, site):
            return stop
        # The account is kept only now, just before its password goes to Taleo.
        login = await accounts.register_claimed(site, provider=AtsProvider.TALEO)
        if login is None:
            return taleo_tried_today(site)
        if not await self._press_register(page, login):
            await accounts.reset_failed(site)
            return taleo_unclear(site)
        return await self._registration_outcome(page, accounts, site, login.email)

    async def _open_registration(self, page: Page) -> bool:
        try:
            await page.locator(_CREATE_ACCOUNT).click(timeout=self.form_timeout_ms)
        except PlaywrightError:
            return False
        # The address stays the sign-in's, so the page is known by its own first box.
        return await appears(page.locator(_USER_NAME), self.form_timeout_ms)

    async def _press_register(self, page: Page, login: Login) -> bool:
        boxes = (
            (_USER_NAME, login.email),
            (f"{_FORM}-password", login.password),
            (f"{_FORM}-passwordConfirm", login.password),
            (f"{_FORM}-email", login.email),
            (f"{_FORM}-emailConfirm", login.email),
        )
        try:
            async with untraced(page, login.password):
                # Filled, never typed with Enter: a Taleo box's Enter submits the form.
                for selector, value in boxes:
                    await page.locator(selector).fill(value, timeout=self.form_timeout_ms)
                    await self.pace()
                await page.locator(_REGISTER).click(timeout=self.form_timeout_ms)
        except PlaywrightError:
            return False
        return True

    async def _registration_outcome(
        self, page: Page, accounts: Accounts, site: str, email: str
    ) -> str:
        landed = 0
        async for _ in until(self.form_timeout_ms / 1000, wait_first=True):
            with contextlib.suppress(PlaywrightError):
                await page.wait_for_load_state("load", timeout=self.form_timeout_ms)
            if await _count(page, _USER_NAME):
                landed = 0
                if words := await _refusal(page):
                    return taleo_not_made(site, words)
            elif 200 <= await _landed(page, site) < 400:
                # Twice in a row, so one look between two pages can't make an account.
                landed += 1
                if landed == 2:
                    await accounts.used(site)
                    return taleo_made(site, email)
            else:
                landed = 0
        await accounts.reset_failed(site)
        return taleo_unclear(site)

    async def fields(self, page: Page) -> list[FormField]:
        return []

    async def detect_blockers(self, page: Page) -> list[str]:
        signals = await read_signals(page)
        blockers = [f"{signals.captcha} challenge"] if signals.captcha else []
        site = host(page.url) or self._site or "this site"
        if await status(page) in GONE:
            blockers.append(POSTING_CLOSED)
        elif self._stop:
            if self._stop not in blockers:
                blockers.append(self._stop)
        elif await _count(page, _SIGN_IN_NAME):
            blockers.append(taleo_account(site))
        else:
            blockers.append(taleo_unknown(site))
        return blockers

    async def submit(self, page: Page, *, after_code: bool = False) -> SubmitResult:
        blocker = self._stop or taleo_account(host(page.url) or "this site")
        return SubmitResult(confirmed=False, url=page.url, clicked=False, blocker=blocker)


async def _count(page: Page, selector: str) -> int:
    with contextlib.suppress(PlaywrightError):
        return await page.locator(selector).count()
    return 0


async def _landed(page: Page, site: str) -> int:
    with contextlib.suppress(PlaywrightError):
        return int(await page.evaluate(_LANDED_JS, [site, f"{_USER_NAME}, {_SIGN_IN_NAME}"]))
    return 0


async def _refusal(page: Page) -> str:
    """Taleo's own words about why it didn't register, or "" while the page says none."""
    with contextlib.suppress(PlaywrightError):
        for shown in await page.locator(_REFUSAL).all():
            if await shown.is_visible() and (words := " ".join((await shown.inner_text()).split())):
                return words[:300]
    return ""
