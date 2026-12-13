"""Workday's account step: making an account on a tenant, signing in with it, and following
the link or code it emails. The pages of the application itself are the adapter's."""

import asyncio
import contextlib
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Protocol
from urllib.parse import urlsplit

import structlog
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Locator, Page

from teky.apply.adapters.base import EmailCheck, FillError, StepError
from teky.apply.adapters.generic import GenericAdapter
from teky.apply.adapters.waiting import appears, until
from teky.apply.adapters.workday_account import (
    SIGN_IN_FAILED,
    VERIFY_EMAIL,
    VERIFY_EMAIL_HELP,
    VERIFY_EMAIL_SENT_HELP,
    resend_recent,
    resend_waiting,
    reset_failed,
    reset_recent,
    reset_stopped,
)
from teky.apply.browser import masked_screenshot, untraced
from teky.apply.escalation import read_signals
from teky.apply.form import clean
from teky.domain.enums import AtsProvider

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
_FORGOT_LINK = '[data-automation-id="forgotPasswordLink"]:visible'
# Under the "Verify your account" error on the sign-in page.
_RESEND = f'{_AUTH} [data-automation-id="resendAccountVerificationLink"]:visible'
# The page an emailed reset link opens: a new password, typed twice.
_NEW_PASSWORDS = 'input[type="password"]:visible'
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
# Workday's "An email has been sent to you." after "Forgot your password?".
_SENT_WORDS = re.compile(
    r"email has been sent|sent (?:you )?an email|check your (?:email|inbox)", re.IGNORECASE
)
# Workday's "Failed to resend verification email".
_FAILED_WORDS = re.compile(r"failed to resend", re.IGNORECASE)
_RESET_WORDS = re.compile(
    r"password (?:has been|was) (?:reset|changed|updated)|you can now sign in", re.IGNORECASE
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
_AUTH_CONTROLS_JS = """() => {
  const box = [...document.querySelectorAll("[data-automation-id=signInContent]")].find((el) =>
    el.checkVisibility());
  if (!box) return null;
  const id = (el) => el.getAttribute("data-automation-id") || "";
  return {
    clickables: [...box.querySelectorAll("button, a, [role=button], [role=link]")].map(
      (el) => `${el.tagName.toLowerCase()}#${id(el)}:${el.checkVisibility() ? "shown" : "hidden"}`),
    inputs: [...box.querySelectorAll("input")].map((el) => id(el)),
  };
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
# Create Account sent on to a plain sign-in form, saying nothing more. Seen on several
# employers for an address that already had an account: Workday mailed nothing.
SIGN_IN_FORM = "sign in"
# Asked Workday to email a password reset link.
RESET_SENT = "reset"
# Teky asks a tenant to reset the password at most this often, however many runs refuse.
RESET_EVERY = timedelta(days=1)
# Likewise for clicking Resend Account Verification.
RESEND_EVERY = timedelta(days=1)
# Likewise for pressing Taleo's Register.
REGISTER_EVERY = timedelta(days=1)
# Clicked Resend Account Verification; the mail it sends is waited for.
RESEND_SENT = "resent"
# Long enough for a page between two others, which can show a spinner for seconds.
_GONE_S = 8.0
_FORM_S = 2.0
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
    password_reset_at: datetime | None = None
    verify_resent_at: datetime | None = None
    # Set when a reset didn't get Teky signed in; nothing is tried on the tenant until cleared.
    reset_failed_at: datetime | None = None
    # When Teky last pressed Taleo's Register; it does so once a day at most.
    register_tried_at: datetime | None = None


class Accounts(Protocol):
    """Where the accounts Teky makes on Workday tenants are kept (services.ats_accounts)."""

    async def login(self, tenant: str, *, provider: AtsProvider = AtsProvider.WORKDAY) -> Login: ...

    async def held(self, tenant: str) -> Login | None:
        """The tenant's account if one is kept, without making one."""
        ...

    async def register_claimed(
        self, tenant: str, *, provider: AtsProvider = AtsProvider.WORKDAY
    ) -> Login | None:
        """Keeps the tenant's account (made if new) and claims its one Register of the day, so
        the password is stored before the ATS is sent it; None when it's already taken."""
        ...

    async def link_opened(self, tenant: str) -> None: ...

    async def used(self, tenant: str) -> None: ...

    async def reset_asked(self, tenant: str) -> bool:
        """Claims the tenant's one reset of the day; False when it's already taken."""
        ...

    async def resend_asked(self, tenant: str) -> bool:
        """Claims the tenant's one Resend click of the day; False when it's already taken."""
        ...

    async def new_password(self, tenant: str) -> str:
        """Makes, keeps and returns the password a reset sets, before Workday is sent it."""
        ...

    async def reset_done(self, tenant: str) -> None: ...

    async def reset_failed(self, tenant: str, *, restore: str | None = None) -> None: ...


def _may_reset(login: Login) -> bool:
    asked = login.password_reset_at
    return asked is None or datetime.now(UTC) - asked >= RESET_EVERY


def _lines(text: str | None) -> set[str]:
    return {line for t in (text or "").splitlines() if (line := clean(t))}


def _may_resend(login: Login) -> bool:
    asked = login.verify_resent_at
    return asked is None or datetime.now(UTC) - asked >= RESEND_EVERY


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
    _create_clicked: datetime | None
    # What to say if the mail Teky waits for never turns up.
    _no_mail_help: str
    _problem: str | None
    # The password was just reset, so this sign-in is the one that shows whether it worked.
    _just_reset: bool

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
        just_reset, self._just_reset = self._just_reset, False
        if login.reset_failed_at is not None:
            self._problem = f"{SIGN_IN_FAILED}: {reset_stopped(login.tenant)}"
            log.info("apply.workday_sign_in", tenant=login.tenant, state="stopped")
            return
        # A reset only works on an account that's there, whatever Teky knew of it before.
        known = login.known or just_reset
        if await page.locator(_EMAIL_SIGN_IN).count():
            # Some tenants open on Google and LinkedIn buttons; only email is ever used.
            await page.locator(_EMAIL_SIGN_IN).first.click()
            await page.locator(_EMAIL).first.wait_for(timeout=self.page_timeout_ms)
        async with untraced(page, login.password):
            state = await (self._with_password(page, login) if known else self._create(page, login))
            # Workday mails a link only for an account it took as new; for one it already had,
            # it sends nothing, so any mail in the inbox is from long before. OWN_SIGN_IN can
            # mean either: CVS sends a new account there, an address Workday had lands there too.
            mailed = None if state in ("exists", SIGN_IN_FORM) else self._create_clicked
            # Only "verify" straight after Create says the mail was sent.
            sent = mailed is not None and state == "verify"
            asked = False
            if state in ("exists", SIGN_IN_FORM):
                # Made on an earlier run that never got as far as signing in, or (quietly) by
                # someone else before.
                state, asked = await self._with_password(page, login), True
            if state == OWN_SIGN_IN:
                # Where CVS sends a new account: its own sign-in page, out of the application.
                state, asked = await self._sign_in_on_own_page(page, login), True
            await self._note(page, "answer")
        if _REFUSED_WORDS.search(state):
            state = await self._refused(
                page, login, state, just_reset=just_reset, signed_in=known or asked
            )
        if state == LEFT:
            # Signed in, but on Workday's home page rather than the job's.
            state = "in" if await self._back_to_application(page) else "Workday asked again"
        if state == "in":
            await self.accounts.used(login.tenant)
        elif state == "verify":
            if mailed is None:
                state = await self._resend(page, login)
            else:
                self._wait_for_link(login, mailed, sent=sent)
        elif state not in ("captcha", RESET_SENT):
            self._problem = f"{SIGN_IN_FAILED}: {state}"
        log.info("apply.workday_sign_in", tenant=login.tenant, state=state.split(":")[0])

    def _wait_for_link(self, login: Login, mailed: datetime, *, sent: bool) -> None:
        self._waiting = EmailCheck(tenant=login.tenant, since=mailed)
        self._no_mail_help = VERIFY_EMAIL_SENT_HELP if sent else VERIFY_EMAIL_HELP

    async def _resend(self, page: Page, login: Login) -> str:
        """Workday's "Resend Account Verification" for an account Teky made, asked once a day.
        Nothing Teky clicked this run made Workday send a link, and the one from when the
        account was made has expired by now. Only mail from after the click is read."""
        assert self.accounts is not None
        # _refused may have signed in with another run's password since `login` was read.
        login = await self.accounts.login(login.tenant)
        if (stop := await self._resend_stop(page, login)) is not None:
            self._problem = f"{VERIFY_EMAIL}: {VERIFY_EMAIL_HELP}{stop}"
            return "verify"
        if (await read_signals(page)).captcha:
            return await self._resend_captcha(page, login, clicked=False)
        box = page.locator(_EMAIL).first
        if not await box.input_value(timeout=self.settle_ms):
            await self._type(page, _EMAIL, login.email)
        await self.pace()
        # Claimed before the click, so a run that dies after it still counts as the day's.
        if not await self.accounts.resend_asked(login.tenant):
            self._problem = f"{VERIFY_EMAIL}: {VERIFY_EMAIL_HELP} {resend_recent(login.tenant)}"
            return "verify"
        before = {clean(t) for t in await page.locator(_ERRORS).all_inner_texts()}
        # The hint above the button may already say "check your inbox".
        before_lines = _lines(await page.evaluate(_AUTH_TEXT_JS))
        clicked_at = datetime.now(UTC)
        await page.locator(_RESEND).first.click()
        answer = NO_ANSWER
        async for _ in until(self.page_timeout_ms / 1000):
            with contextlib.suppress(PlaywrightError):
                if (await read_signals(page)).captcha:
                    return await self._resend_captcha(page, login, clicked=True)
                # The error that sent Teky here may stay on the page.
                errors = [
                    e
                    for t in await page.locator(_ERRORS).all_inner_texts()
                    if (e := clean(t)) not in before
                ]
                # Some tenants draw the confirmation as an error, so the words come first.
                new_lines = _lines(await page.evaluate(_AUTH_TEXT_JS)) - before_lines
                shown = [*new_lines, *errors]
                if any(_SENT_WORDS.search(t) and not _FAILED_WORDS.search(t) for t in shown):
                    answer = RESEND_SENT
                    break
                if errors:
                    answer = "; ".join(errors)
                    break
        await self._note(page, "resend-asked")
        log.info("apply.workday_resend_asked", tenant=login.tenant, sent=answer == RESEND_SENT)
        # Only an error says no email is coming; a page that says nothing may still send one.
        if answer not in (RESEND_SENT, NO_ANSWER):
            asked = f"(Teky asked for a new link, and Workday answered: {answer})"
            self._problem = f"{VERIFY_EMAIL}: {VERIFY_EMAIL_HELP} {asked}"
            return "verify"
        self._waiting = EmailCheck(tenant=login.tenant, since=clicked_at)
        self._no_mail_help = resend_waiting(login.tenant)
        return RESEND_SENT

    async def _resend_captcha(self, page: Page, login: Login, *, clicked: bool) -> str:
        await self._note(page, "resend-captcha")
        # "asked" is the day's claim, which only a click spends.
        event = "apply.workday_resend_asked" if clicked else "apply.workday_resend_captcha"
        log.info(event, tenant=login.tenant, captcha=True, clicked=clicked)
        return "captcha"

    async def _resend_stop(self, page: Page, login: Login) -> str | None:
        """Why Teky leaves the Resend click to the person: None when it may go ahead, else
        what to add to the stop (nothing, or the once-a-day note)."""
        # Teky's own password got this answer, so the account is its own; where a reset was
        # needed, the account was someone's by hand.
        why, stop = "", None
        if login.password_reset_at is not None or login.reset_failed_at is not None:
            why, stop = "reset", ""
        elif not _may_resend(login):
            why, stop = "recent", f" {resend_recent(login.tenant)}"
        elif not await page.locator(_RESEND).count():
            why, stop = "no_button", ""
        elif not await page.locator(_EMAIL).count():
            why, stop = "no_email_box", ""
        if stop is not None:
            log.info("apply.workday_resend_skipped", tenant=login.tenant, why=why)
        return stop

    async def _refused(
        self, page: Page, login: Login, refused: str, *, just_reset: bool, signed_in: bool
    ) -> str:
        """What follows Workday refusing the password: one reset a day, and after a reset that
        didn't help, nothing more. Making an account that Workday refused is no reason."""
        assert self.accounts is not None
        if just_reset:
            await self.accounts.reset_failed(login.tenant)
            return f"{refused} {reset_failed(login.tenant, set_one=True)}"
        if not signed_in:
            return refused
        # Another run may have reset it meanwhile; its password gets the one try instead.
        fresh = await self.accounts.login(login.tenant)
        if fresh.reset_failed_at is not None:
            return reset_stopped(login.tenant)
        if fresh.password != login.password:
            async with untraced(page, fresh.password):
                state = await self._with_password(page, fresh)
            if not _REFUSED_WORDS.search(state):
                return state
            login, refused = fresh, state
        if _may_reset(login) and await page.locator(_FORGOT_LINK).count():
            return await self._ask_reset(page, login, refused)
        if not login.known:
            refused = f"{refused} {ALREADY_THERE}"
        if not _may_reset(login):
            refused = f"{refused} {reset_recent(login.tenant)}"
        return refused

    async def _ask_reset(self, page: Page, login: Login, refused: str) -> str:
        """Workday's "Forgot your password?" for the account's email, asked once; the emailed
        link is followed by verify_email."""
        assert self.accounts is not None
        await self.pace()
        await page.locator(_FORGOT_LINK).first.click()
        if not await self._forgot_form(page):
            return f"{refused} (and Workday's Forgot your password? form didn't open)"
        if (await read_signals(page)).captcha:
            return "captcha"
        await self._type(page, _EMAIL, login.email)
        await self._note(page, "forgot")
        asked_at = datetime.now(UTC)
        # Claimed before the click, so a run that dies after it still counts as the day's reset.
        if not await self.accounts.reset_asked(login.tenant):
            return f"{refused} {reset_recent(login.tenant)}"
        await self._press(page, f"{_AUTH} button[type=submit]")
        answer = NO_ANSWER
        async for _ in until(self.page_timeout_ms / 1000):
            with contextlib.suppress(PlaywrightError):
                if (await read_signals(page)).captcha:
                    return "captcha"
                if errors := [clean(t) for t in await page.locator(_ERRORS).all_inner_texts()]:
                    answer = "; ".join(errors)
                    break
                if _SENT_WORDS.search(await page.evaluate(_AUTH_TEXT_JS) or ""):
                    answer = RESET_SENT
                    break
        await self._note(page, "reset-asked")
        log.info("apply.workday_reset_asked", tenant=login.tenant, sent=answer == RESET_SENT)
        # Only an error says no email is coming; a page that says nothing may still send one.
        if answer not in (RESET_SENT, NO_ANSWER):
            return f"{refused} (Teky asked for a password reset, and Workday answered: {answer})"
        self._waiting = EmailCheck(tenant=login.tenant, since=asked_at, reset=True)
        return RESET_SENT

    async def _forgot_form(self, page: Page) -> bool:
        # The sign-in form's own email box is there until the forgot form replaces it.
        async for _ in until(self.page_timeout_ms / 1000):
            with contextlib.suppress(PlaywrightError):
                if await page.locator(_EMAIL).count() and not await page.locator(_PASSWORD).count():
                    return True
        return False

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

    async def _note(self, page: Page, name: str, *, hide: str = "") -> None:
        # The trace is off while a password is on the page; this is what's left to go on.
        await masked_screenshot(page, f"sign-in-{name}")
        with contextlib.suppress(PlaywrightError, TimeoutError):
            async with asyncio.timeout(5):
                text = await page.evaluate(_AUTH_TEXT_JS)
                if text is None:
                    # No sign-in box, like the page an emailed link opens.
                    text = await page.evaluate("() => document.body.innerText")
            if hide:
                # The emailed link's page can echo the token in its URL.
                text = (text or "").replace(hide, "")
            log.info("apply.workday_auth_view", step=name, text=clean(text or "")[:400])
            # Ids, tags and visibility only, no text or values: what the locators above have
            # to match, for when they miss.
            controls = await page.evaluate(_AUTH_CONTROLS_JS)
            if controls is not None:
                log.info("apply.workday_auth_controls", step=name, **controls)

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
        self._create_clicked = datetime.now(UTC)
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
        # Workday keeps the last refusal on screen until the new answer arrives, and may redraw
        # it or reload the page meanwhile, so it is known by its words, not its element.
        stale = frozenset(map(clean, await page.locator(_ERRORS).all_inner_texts()))
        await self._press(page, _SIGN_IN_BUTTON)
        return await self._auth_outcome(page, stale=stale)

    async def _press(self, page: Page, button: str) -> None:
        overlay = page.locator(_AUTH_SUBMIT)
        await (overlay if await overlay.count() else page.locator(button)).first.click()

    async def _auth_outcome(
        self, page: Page, *, creating: bool = False, stale: frozenset[str] = frozenset()
    ) -> str:
        # A page stuck mid-navigation never answers a check, so the wait as a whole is bounded.
        try:
            async with asyncio.timeout(self.page_timeout_ms / 1000 + 5):
                state = await self._await_auth(page, creating=creating, stale=stale)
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

    async def _await_auth(
        self, page: Page, *, creating: bool, stale: frozenset[str] = frozenset()
    ) -> str:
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
                if answer := await self._auth_answer(page, stale):
                    return answer
                # Held a moment, in case the form only passes by on the way in.
                if not creating or not await self._plain_sign_in(page):
                    form_since = None
                elif form_since is None:
                    form_since = loop.time()
                elif loop.time() - form_since >= _FORM_S:
                    return SIGN_IN_FORM
            if loop.time() >= deadline:
                return await self._last_word(page, stale)
            await asyncio.sleep(0.25)
        # Signed in either way; if the first page never finishes drawing, fields() says so.
        with contextlib.suppress(StepError, PlaywrightError):
            if await self._on_step(page):
                await self._step_ready(page)
        return "in"

    async def _last_word(self, page: Page, stale: frozenset[str]) -> str:
        # Only the old refusals can be left: a second identical one is still the answer.
        if stale:
            with contextlib.suppress(PlaywrightError):
                if answer := await self._auth_answer(page):
                    return answer
        return NO_ANSWER

    async def _plain_sign_in(self, page: Page) -> bool:
        return bool(
            await page.locator(_PASSWORD).count()
            and not await page.locator(_VERIFY_PASSWORD).count()
            and not await page.locator(_ERRORS).count()
            and not await page.locator(_SPINNER).count()
        )

    async def _auth_answer(self, page: Page, stale: frozenset[str] = frozenset()) -> str | None:
        """What the sign-in box says back, if it has said anything yet."""
        if (await read_signals(page)).captcha:
            return "captcha"
        if await page.locator(_EMAIL_SIGN_IN).count():
            return OWN_SIGN_IN
        # Read in one go: the app redraws the sign-in box while it waits for an answer.
        text = await page.evaluate(_AUTH_TEXT_JS)
        if text is None:
            return None
        texts = await page.locator(_ERRORS).all_inner_texts()
        errors = [e for e in map(clean, texts) if e not in stale]
        # The verify error can be drawn between the two reads, so it counts from either.
        if _VERIFY_WORDS.search(text) or any(_VERIFY_WORDS.search(e) for e in errors):
            return "verify"
        if any(_EXISTS_WORDS.search(e) for e in errors):
            return "exists"
        return "; ".join(errors) or None

    async def email_check(self, page: Page) -> EmailCheck | None:
        return self._waiting

    async def verify_email(self, page: Page, proof: str) -> None:
        check = self._waiting
        if check is None or self.accounts is None:
            raise FillError("Workday isn't waiting for an emailed link")
        if check.reset:
            await self._reset_password(page, check, proof)
            return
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
            await self._note(page, "link", hide=proof)
            # Signing in again also moves off the link's page, which has its token in the URL.
            await self.open(page, self._entry)

    async def _reset_password(self, page: Page, check: EmailCheck, link: str) -> None:
        """Sets a new password from the emailed reset link, keeps it, and signs in with it."""
        assert self.accounts is not None
        site = check.tenant
        if tenant_key(link).split("/")[0] != site.split("/")[0]:
            raise FillError("the emailed link doesn't go to the company's Workday site")
        self._waiting = None
        problem: str | None = None
        async with untraced(page, link):
            await self._goto(page, link)
            boxes = page.locator(_NEW_PASSWORDS)
            if not await appears(boxes.nth(1), self.page_timeout_ms):
                problem = "the emailed reset link's page asked for no new password"
            elif (await read_signals(page)).captcha:
                problem = "the emailed reset link's page wants a CAPTCHA solved"
            if problem is not None:
                self._problem = f"{SIGN_IN_FAILED}: {problem} {reset_recent(site)}"
            else:
                before = await self.accounts.login(site)
                password = await self.accounts.new_password(site)
                async with untraced(page, password):
                    await self._type(page, f"{_NEW_PASSWORDS} >> nth=0", password)
                    await self._type(page, f"{_NEW_PASSWORDS} >> nth=1", password)
                    await self._note(page, "new-password")
                    await self._press(page, "button[type=submit]")
                    answer = await self._reset_answer(page)
                    await self._note(page, "password-reset")
                log.info("apply.workday_password_reset", tenant=site, ok=answer is None)
                if answer is None:
                    await self.accounts.reset_done(site)
                    self._just_reset = True
                else:
                    # Turned down outright, the new password never reached Workday; with no
                    # answer at all it may have, so it's kept.
                    turned_down = answer != NO_ANSWER
                    restore = before.password if turned_down else None
                    await self.accounts.reset_failed(site, restore=restore)
                    failed = reset_failed(site, set_one=not turned_down)
                    self._problem = f"{SIGN_IN_FAILED}: {answer} {failed}"
        if self._just_reset:
            await self.open(page, self._entry)
        else:
            # Back to the application's sign-in, off the page with the link's token in its URL.
            await self._enter(page)

    async def _reset_answer(self, page: Page) -> str | None:
        """What the reset link's page said to the new password: None when it took it."""
        gone_since: float | None = None
        loop = asyncio.get_running_loop()
        async for _ in until(self.page_timeout_ms / 1000):
            with contextlib.suppress(PlaywrightError):
                if errors := [clean(t) for t in await page.locator(_ERRORS).all_inner_texts()]:
                    return "; ".join(errors)
                if await page.get_by_text(_RESET_WORDS).count():
                    return None
                # Some pages just move on, to a sign-in or the candidate's home.
                still = await page.locator(_NEW_PASSWORDS).count() >= 2
                if still or await page.locator(_SPINNER).count():
                    gone_since = None
                elif gone_since is None:
                    gone_since = loop.time()
                elif loop.time() - gone_since >= _FORM_S:
                    return None
        return NO_ANSWER
