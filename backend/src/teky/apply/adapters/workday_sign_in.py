"""Workday's account step: making an account on a tenant, signing in with it, and following
the link or code it emails. The pages of the application itself are the adapter's."""

import asyncio
import contextlib
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Protocol
from urllib.parse import urlsplit

import structlog
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Locator, Page

from teky.apply.adapters.base import INBOX_SLACK, EmailCheck, FillError, StepError
from teky.apply.adapters.generic import GenericAdapter
from teky.apply.adapters.workday_account import SIGN_IN_FAILED
from teky.apply.browser import masked_screenshot, untraced
from teky.apply.escalation import read_signals
from teky.apply.form import clean

log = structlog.get_logger()

_AUTH = '[data-automation-id="signInContent"]:visible'
_STEP = '[data-automation-id="progressBarActiveStep"]:visible'
_EMAIL_SIGN_IN = '[data-automation-id="SignInWithEmailButton"]:visible'
_CREATE_LINK = '[data-automation-id="createAccountLink"]:visible'
_SIGN_IN_LINK = '[data-automation-id="signInLink"]:visible'
_EMAIL = f'{_AUTH} [data-automation-id="email"]'
_PASSWORD = f'{_AUTH} [data-automation-id="password"]'
_VERIFY_PASSWORD = f'{_AUTH} [data-automation-id="verifyPassword"]'
# The account's own terms ("I Agree" under the privacy policy); no other box is ticked here.
_TERMS = f'{_AUTH} [data-automation-id="createAccountCheckbox"]'
# Workday lays a transparent click_filter over its auth buttons, which takes the click.
_AUTH_SUBMIT = (
    f'{_AUTH} [data-automation-id="noCaptchaWrapper"] [data-automation-id="click_filter"]'
)
_CREATE_BUTTON = f'{_AUTH} [data-automation-id="createAccountSubmitButton"]'
_SIGN_IN_BUTTON = f'{_AUTH} [data-automation-id="signInSubmitButton"]'
_CODE_BOX = (
    f'{_AUTH} input[autocomplete="one-time-code"], {_AUTH} [data-automation-id="verificationCode"]'
)
_ERRORS = '[data-automation-id="errorMessage"]:visible'
_VERIFY_WORDS = re.compile(
    r"verify your (?:email|account)|verification (?:email|link|code)"
    r"|(?:activate|confirm) your (?:email|account)|(?:not|isn.t) (?:yet )?(?:been )?verified",
    re.IGNORECASE,
)
_EXISTS_WORDS = re.compile(
    r"already (?:exists|in use|registered|has an account)|account with this email",
    re.IGNORECASE,
)
# Workday's catch-all for a refused sign-in.
_REFUSED_WORDS = re.compile(
    r"wrong email|incorrect (?:email|password)|invalid (?:email|password|user)|might be locked",
    re.IGNORECASE,
)
_APPLIED_WORDS = re.compile(
    r"already applied|you.ve applied for this|application (?:for this job )?already exists",
    re.IGNORECASE,
)
_AUTH_TEXT_JS = """() => {
  const box = [...document.querySelectorAll("[data-automation-id=signInContent]")].find((el) =>
    el.checkVisibility());
  if (!box) return null;
  // Some tenants put their alert beside the box instead of in it.
  const alerts = [...document.querySelectorAll("[data-automation-id=alertMessage]")]
    .filter((el) => !box.contains(el) && el.checkVisibility())
    .map((el) => el.innerText);
  return [box.innerText, ...alerts].join("\\n");
}"""
NO_ANSWER = "Workday gave no answer"
# Workday never says an email already has an account: making it again just leads to a sign-in
# that refuses Teky's password.
ALREADY_THERE = (
    "(an account for this email was probably already there with another password, made by "
    "hand or by another Teky; sign in there yourself, or reset its password to the one Teky "
    "shows in Settings)"
)
# Workday's own sign-in page with its Google, LinkedIn and email choices.
OWN_SIGN_IN = "Workday went back to its sign-in choices"
# Signed in, on a page that's neither a sign-in nor the application.
LEFT = "left"
# A new account sent on to a plain sign-in form, saying nothing more.
SIGN_IN_FORM = "sign in"
# Long enough for a page between two others, which can show a spinner for seconds.
_GONE_S = 8.0
_FORM_S = 2.0
# One second past what the inbox reads back before the time it is given.
_INBOX_READ_BACK = INBOX_SLACK + timedelta(seconds=1)
_SPINNER = (
    '[data-automation-id*="oading" i]:visible, [role="progressbar"]:visible, '
    '[aria-busy="true"]:visible'
)


@dataclass(frozen=True, slots=True)
class Login:
    tenant: str
    email: str
    password: str = field(repr=False)
    # Teky signed in with it before, or opened its emailed link: sign in, don't create.
    known: bool
    created_at: datetime
    link_opened_at: datetime | None = None


class Accounts(Protocol):
    """Where the accounts Teky makes on Workday tenants are kept (services.ats_accounts)."""

    async def login(self, tenant: str) -> Login: ...

    async def link_opened(self, tenant: str) -> None: ...

    async def used(self, tenant: str) -> None: ...


def tenant_key(url: str) -> str:
    """The tenant an account belongs to: its own host, or the host plus the tenant's name on
    the shared myworkdaysite.com hosts (wd1.myworkdaysite.com/recruiting/acme/...)."""
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    path = [p for p in parts.path.split("/") if p]
    if host.startswith("wd") and host.endswith("myworkdaysite.com") and "recruiting" in path:
        index = path.index("recruiting")
        if index + 1 < len(path):
            return f"{host}/{path[index + 1].lower()}"
    return host


class WorkdaySignIn(GenericAdapter):
    """The Workday adapter's sign-in. The adapter keeps the fields named here and knows where
    the application's own pages are."""

    accounts: Accounts | None
    page_timeout_ms: float
    _entry: str
    _waiting: EmailCheck | None
    _link_spent: bool
    _problem: str | None

    async def _enter(self, page: Page) -> bool:
        raise NotImplementedError

    async def _on_step(self, page: Page) -> bool:
        raise NotImplementedError

    async def _step_ready(self, page: Page) -> None:
        raise NotImplementedError

    async def _sign_in(self, page: Page) -> None:
        if self.accounts is None or not await page.locator(_AUTH).count():
            return
        login = await self.accounts.login(tenant_key(page.url))
        if await page.locator(_EMAIL_SIGN_IN).count():
            # Some tenants open on Google and LinkedIn buttons; only email is ever used.
            await page.locator(_EMAIL_SIGN_IN).first.click()
            await page.locator(_EMAIL).first.wait_for(timeout=self.page_timeout_ms)
        async with untraced(page, login.password):
            state = await (
                self._with_password(page, login) if login.known else self._create(page, login)
            )
            asked = False
            if state in ("exists", SIGN_IN_FORM):
                # Made on an earlier run that never got as far as signing in, or (quietly) by
                # someone else before.
                state, asked = await self._with_password(page, login), True
            if state == OWN_SIGN_IN:
                # Where CVS sends a new account: its own sign-in page, out of the application.
                state, asked = await self._sign_in_on_own_page(page, login), True
            await self._note(page, "answer")
        if asked and not login.known and _REFUSED_WORDS.search(state):
            state = f"{state} {ALREADY_THERE}"
        if state == LEFT:
            # Signed in, but on Workday's home page rather than the job's.
            state = "in" if await self._back_to_application(page) else "Workday asked again"
        if state == "in":
            await self.accounts.used(login.tenant)
        elif state == "verify":
            # A link opened before is spent whatever Workday said, so only newer mail counts.
            # The inbox reads back a little before `since`; start past that, or the spent
            # link's own mail is found again.
            since = login.created_at
            self._link_spent = login.link_opened_at is not None
            if login.link_opened_at is not None:
                since = max(since, login.link_opened_at + _INBOX_READ_BACK)
            self._waiting = EmailCheck(tenant=login.tenant, since=since)
        elif state != "captcha":
            self._problem = f"{SIGN_IN_FAILED}: {state}"
        log.info("apply.workday_sign_in", tenant=login.tenant, state=state.split(":")[0])

    async def _sign_in_on_own_page(self, page: Page, login: Login) -> str:
        await self._note(page, "own-page")
        await self.pace()
        await page.locator(_EMAIL_SIGN_IN).first.click()
        await page.locator(_EMAIL).first.wait_for(timeout=self.page_timeout_ms)
        return await self._with_password(page, login)

    async def _back_to_application(self, page: Page) -> bool:
        if not await self._enter(page):
            return False
        with contextlib.suppress(StepError):
            await self._step_ready(page)
        return await self._on_step(page)

    async def _note(self, page: Page, name: str) -> None:
        # The trace is off while a password is on the page; this is what's left to go on.
        await masked_screenshot(page, f"sign-in-{name}")
        with contextlib.suppress(PlaywrightError, TimeoutError):
            async with asyncio.timeout(5):
                text = await page.evaluate(_AUTH_TEXT_JS)
            log.info("apply.workday_auth_view", step=name, text=clean(text or "")[:400])

    async def _type(self, page: Page, selector: str, text: str) -> None:
        box = page.locator(selector).first
        await box.fill(text)
        await self.pace()

    async def _create(self, page: Page, login: Login) -> str:
        if not await page.locator(_VERIFY_PASSWORD).count():
            await page.locator(_CREATE_LINK).first.click()
            await page.locator(_VERIFY_PASSWORD).first.wait_for(timeout=self.page_timeout_ms)
        # Nothing gets typed into a page that wants a CAPTCHA solved; that's for a person.
        if (await read_signals(page)).captcha:
            return "captcha"
        await self._type(page, _EMAIL, login.email)
        await self._type(page, _PASSWORD, login.password)
        await self._type(page, _VERIFY_PASSWORD, login.password)
        terms = page.locator(_TERMS)
        if await terms.count() and not await terms.first.is_checked():
            try:
                await terms.first.check(timeout=self.settle_ms)
            except PlaywrightError:
                # The box can sit under its styled stand-in; its label ticks it as well.
                box_id = await terms.first.get_attribute("id")
                await page.locator(f'label[for="{box_id}"]').first.click()
            await self.pace()
        await self._note(page, "creating")
        await self._press(page, _CREATE_BUTTON)
        return await self._auth_outcome(page, creating=True)

    async def _with_password(self, page: Page, login: Login) -> str:
        if (
            await page.locator(_VERIFY_PASSWORD).count()
            or not await page.locator(_PASSWORD).count()
        ):
            await page.locator(_SIGN_IN_LINK).first.click()
            await page.locator(_PASSWORD).first.wait_for(timeout=self.page_timeout_ms)
        if (await read_signals(page)).captcha:
            return "captcha"
        await self._type(page, _EMAIL, login.email)
        await self._type(page, _PASSWORD, login.password)
        await self._note(page, "with-password")
        await self._press(page, _SIGN_IN_BUTTON)
        return await self._auth_outcome(page)

    async def _press(self, page: Page, button: str) -> None:
        overlay = page.locator(_AUTH_SUBMIT)
        await (overlay if await overlay.count() else page.locator(button)).first.click()

    async def _auth_outcome(self, page: Page, *, creating: bool = False) -> str:
        # A page stuck mid-navigation never answers a check, so the wait as a whole is bounded.
        try:
            async with asyncio.timeout(self.page_timeout_ms / 1000 + 5):
                state = await self._await_auth(page, creating=creating)
        except TimeoutError:
            state = NO_ANSWER
        if state == NO_ANSWER and await self._shows(page, page.locator(_EMAIL_SIGN_IN)):
            return OWN_SIGN_IN
        return state

    async def _shows(self, page: Page, target: Locator) -> bool:
        try:
            async with asyncio.timeout(5):
                return bool(await target.count())
        except (PlaywrightError, TimeoutError):
            return False

    async def _await_auth(self, page: Page, *, creating: bool) -> str:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.page_timeout_ms / 1000
        gone_since: float | None = None
        form_since: float | None = None
        while True:
            with contextlib.suppress(PlaywrightError):
                # Signed in to a job already applied for counts too; fields() says so.
                if await self._on_step(page) or await page.get_by_text(_APPLIED_WORDS).count():
                    break
                # No sign-in box and no application under it, with nothing still loading:
                # signed in, somewhere else.
                if await page.locator(f"{_AUTH}, {_STEP}, {_SPINNER}").count():
                    gone_since = None
                elif gone_since is None:
                    gone_since = loop.time()
                elif loop.time() - gone_since >= _GONE_S:
                    return LEFT
                if answer := await self._auth_answer(page):
                    return answer
                # Held a moment, in case the form only passes by on the way in.
                if not creating or not await self._plain_sign_in(page):
                    form_since = None
                elif form_since is None:
                    form_since = loop.time()
                elif loop.time() - form_since >= _FORM_S:
                    return SIGN_IN_FORM
            if loop.time() >= deadline:
                return NO_ANSWER
            await asyncio.sleep(0.25)
        # Signed in either way; if the first page never finishes drawing, fields() says so.
        with contextlib.suppress(StepError, PlaywrightError):
            if await self._on_step(page):
                await self._step_ready(page)
        return "in"

    async def _plain_sign_in(self, page: Page) -> bool:
        return bool(
            await page.locator(_PASSWORD).count()
            and not await page.locator(_VERIFY_PASSWORD).count()
            and not await page.locator(_ERRORS).count()
            and not await page.locator(_SPINNER).count()
        )

    async def _auth_answer(self, page: Page) -> str | None:
        """What the sign-in box says back, if it has said anything yet."""
        if (await read_signals(page)).captcha:
            return "captcha"
        if await page.locator(_EMAIL_SIGN_IN).count():
            return OWN_SIGN_IN
        # Read in one go: the app redraws the sign-in box while it waits for an answer.
        text = await page.evaluate(_AUTH_TEXT_JS)
        if text is None:
            return None
        if _VERIFY_WORDS.search(text):
            return "verify"
        errors = [clean(t) for t in await page.locator(_ERRORS).all_inner_texts()]
        if any(_EXISTS_WORDS.search(e) for e in errors):
            return "exists"
        return "; ".join(errors) or None

    async def email_check(self, page: Page) -> EmailCheck | None:
        return self._waiting

    async def verify_email(self, page: Page, proof: str) -> None:
        check = self._waiting
        if check is None or self.accounts is None:
            raise FillError("Workday isn't waiting for an emailed link")
        async with untraced(page, proof):
            link = proof.startswith(("http://", "https://"))
            if link:
                # Only a link back to the tenant's own site is followed.
                if tenant_key(proof).split("/")[0] != check.tenant.split("/")[0]:
                    raise FillError("the emailed link doesn't go to the company's Workday site")
            else:
                if not await page.locator(_CODE_BOX).count():
                    raise FillError("Workday shows no box for the emailed code")
                await self._type(page, _CODE_BOX, proof)
            # Once the proof may reach Workday it is spent, so note it before the page loads: a
            # worker lost mid-load must not leave the link looking unopened.
            await self.accounts.link_opened(check.tenant)
            if link:
                await self._goto(page, proof)
            else:
                await self._press(page, f"{_AUTH} button[type=submit]")
            await page.wait_for_load_state("load")
            # The app sends the proof on only after the page has loaded; leaving first
            # loses it.
            with contextlib.suppress(PlaywrightError):
                await page.wait_for_load_state("networkidle", timeout=self.page_timeout_ms)
            # Signing in again also moves off the link's page, which has its token in the URL.
            await self.open(page, self._entry)
