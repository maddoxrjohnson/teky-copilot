"""Workday: an account per company, then a form spread over several pages.

The pages are filled one at a time and left with Workday's own Next button, so its checks run
the way they do for a person. The fields of every page are kept under that page's title, which
makes the whole wizard one form to review.
"""

import asyncio
import contextlib
import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any, ClassVar, Protocol
from urllib.parse import urlsplit

import structlog
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Locator, Page

from teky.apply.adapters.base import (
    ALREADY_APPLIED,
    SIGN_IN_FAILED,
    VERIFY_EMAIL,
    WORKDAY_ACCOUNT,
    EmailCheck,
    FillError,
    FillReport,
    StepError,
    SubmitResult,
)
from teky.apply.adapters.choices import first_choice, matching_lines, option_for
from teky.apply.adapters.generic import (
    CLOSED_POSTING,
    GenericAdapter,
)
from teky.apply.browser import masked_screenshot, untraced
from teky.apply.escalation import CONFIRMATION, read_signals
from teky.apply.form import FormField, clean, close_menus, extract_fields
from teky.apply.sheet import Answer, Documents

log = structlog.get_logger()

WORKDAY_HOSTS = ("myworkdayjobs.com", "myworkdaysite.com", "myworkday.com")
# Between a page's title and the field's selector in a key: "My Information :: #input-3".
STEP_SEPARATOR = " :: "
NOT_AT_REVIEW = "not on Workday's review page, so there's nothing to submit yet"


def _aid(*ids: str) -> str:
    return ", ".join(f'[data-automation-id="{i}"]' for i in ids)


_APPLY = '[data-automation-id="adventureButton"]:visible'
# The only way in Teky takes. "Autofill with Resume" and "Use My Last Application" fill the
# form from Workday's own guesses, and the LinkedIn and Indeed options are never used.
_MANUAL = '[data-automation-id="applyManually"]:visible'
_AUTH = '[data-automation-id="signInContent"]:visible'
_STEP = '[data-automation-id="progressBarActiveStep"]:visible'
_FLOW = _aid("applyFlowPage")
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
# CVS lists a page's errors by each field instead, under its "Errors Found" banner.
_STEP_ERRORS = f'{_ERRORS}, [data-automation-id="inputAlert"]:visible'
_NEXT = (
    '[data-automation-id="pageFooterNextButton"]:visible,'
    ' [data-automation-id="bottom-navigation-next-button"]:visible'
)
_SUBMIT = f'{_NEXT}, [data-automation-id="pageFooterSubmitButton"]:visible'
_LOADING = '[data-automation-id="applyFlowLoadingPage"]:visible'
# Entries Workday adds itself when it reads the resume.
_ENTRIES = '[data-automation-id^="workExperience-"], [data-automation-id^="education-"]'
_UPLOADED = (
    '[data-automation-id^="file-upload-item"], [data-automation-id="file-upload-successful"]'
)
_UPLOADED_NAME = '[data-automation-id="file-upload-item-name"]'
_DATE_WRAPPER = "[data-automation-id=dateInputWrapper]"
_DATE_PARTS = "input[data-automation-id^=dateSection][data-automation-id$=-input]"

# On Review the same footer button submits, so Next is only clicked when it says it goes on.
_CONTINUE_TEXT = re.compile(r"next|continue|save (?:and|&) continue", re.IGNORECASE)
_SUBMIT_TEXT = re.compile(r"\bsubmit\b", re.IGNORECASE)
_REVIEW_TITLE = re.compile(r"\breview\b", re.IGNORECASE)
_SIGN_IN_STEP = re.compile(r"sign in|create account", re.IGNORECASE)
_VERIFY_WORDS = re.compile(
    r"verify your (?:email|account)|verification (?:email|link|code)"
    r"|(?:activate|confirm) your (?:email|account)|(?:not|isn.t) (?:yet )?(?:been )?verified",
    re.IGNORECASE,
)
_EXISTS_WORDS = re.compile(
    r"already (?:exists|in use|registered|has an account)|account with this email",
    re.IGNORECASE,
)
_APPLIED_WORDS = re.compile(
    r"already applied|you.ve applied for this|application (?:for this job )?already exists",
    re.IGNORECASE,
)
_SUBMITTED_WORDS = re.compile(
    r"application submitted|congratulations|thank(s| you) for applying", re.IGNORECASE
)

_AUTH_TEXT_JS = """() => {
  const box = [...document.querySelectorAll("[data-automation-id=signInContent]")].find((el) =>
    el.checkVisibility());
  return box ? box.innerText : null;
}"""
_ADD = '[data-automation-id="add-button"], button:text-matches("^add( another)?$", "i")'
# Each of My Experience's sections, as {name, id, entries}: the group its heading labels, and how
# many entries it has, by their "Work Experience 2" headings or their numbered field ids.
_SECTIONS_JS = """(names) => {
  const out = [];
  for (const group of document.querySelectorAll("[role=group][aria-labelledby]")) {
    const id = group.getAttribute("aria-labelledby");
    const head = document.getElementById(id.split(/\\s+/)[0]);
    const title = (head ? head.textContent : "").trim().toLowerCase();
    const name = names.find((n) => n.toLowerCase() === title);
    if (!name) continue;
    const word = name.replace(/s$/i, "");
    const numbered = new RegExp("^" + word + "s? +[0-9]+$", "i");
    const headings = [...group.querySelectorAll("h3, h4, h5, legend, [role=heading]")]
      .filter((h) => numbered.test(h.textContent.trim())).length;
    const ids = new Set();
    for (const el of group.querySelectorAll("[id], [data-fkit-id]")) {
      const m = (el.getAttribute("data-fkit-id") || el.id).match(/^[a-z]+-(\\d+)--/i);
      if (m) ids.add(m[1]);
    }
    out.push({ name, id, entries: Math.max(headings, ids.size) });
  }
  return out;
}"""
# "Something went wrong. Please refresh the page and then try again." with an error code.
_WENT_WRONG = re.compile(r"something went wrong", re.IGNORECASE)
NO_ANSWER = "Workday gave no answer"
# Workday's own sign-in page with its Google, LinkedIn and email choices.
OWN_SIGN_IN = "Workday went back to its sign-in choices"
# Signed in, on a page that's neither a sign-in nor the application.
LEFT = "left"
# Long enough for a page between two others, which can show a spinner for seconds.
_GONE_S = 8.0
_SPINNER = (
    '[data-automation-id*="oading" i]:visible, [role="progressbar"]:visible, '
    '[aria-busy="true"]:visible'
)
_STEP_TITLE_JS = """el => {
  const labels = [...el.querySelectorAll("label")].map((l) => l.textContent.trim());
  const named = labels.filter((t) => t && !/^(current )?step \\d+ of \\d+$/i.test(t));
  return named[named.length - 1] || el.textContent.trim();
}"""
# The active step's title, if any, and whether a sign-in box shows.
_STEP_NOW_JS = (
    """() => {
  const shown = (sel) => [...document.querySelectorAll(sel)].find((el) => el.checkVisibility());
  const step = shown('[data-automation-id="progressBarActiveStep"]');
  const title = """
    + _STEP_TITLE_JS
    + """;
  const auth = shown('[data-automation-id="signInContent"]');
  return { title: step ? title(step) : null, auth: !!auth };
}"""
)
# Whether the page says this itself: not in the posting's description, and not in a question
# like "Have you already applied to us in the last six months?".
_SAYS_JS = """(source) => {
  const pattern = new RegExp(source, "i");
  const asked =
    "[data-automation-id=jobPostingDescription], label, legend, fieldset, button, select, " +
    "[role=listbox], [data-automation-id^=formField]";
  return [...document.querySelectorAll("body *")].some(
    (el) =>
      !el.children.length &&
      pattern.test(el.textContent || "") &&
      !el.closest(asked) &&
      el.checkVisibility(),
  );
}"""
# Some of CVS's boxes get a new random id (eas51, then oet66) on every visit, so a key made
# from one never matches the reviewed form. Workday's own ids have "--" in them and stay put.
_WHERE_JS = f"""el => {{
  const aid = el.getAttribute("data-automation-id");
  const byAid = aid && `[data-automation-id=${{JSON.stringify(aid)}}]`;
  const random = !!el.id && !el.id.includes("--");
  return {{
    outside: !!document.querySelector({_FLOW!r}) && !el.closest({_FLOW!r}),
    entry: !!el.closest({_ENTRIES!r}),
    split_date: el.matches({_DATE_WRAPPER!r}),
    by_id: el.id ? `#${{CSS.escape(el.id)}}` : null,
    stable: random && byAid && document.querySelectorAll(byAid).length === 1 ? byAid : null,
  }};
}}"""

_WHERE_ALL_JS = f"""keys => Object.fromEntries(
  keys.map(key => [key, document.querySelector(key)])
    .filter(([, el]) => el)
    .map(([key, el]) => [key, ({_WHERE_JS})(el)])
)"""


def _stable(key: str, where: Mapping[str, Any]) -> str:
    return where["stable"] if where["stable"] and key == where["by_id"] else key


_ENTRY_ID = re.compile(r"\b(workExperience|education|language)-(\d+)--")
_ENTRY_NAMES = {
    "workExperience": "Work Experience",
    "education": "Education",
    "language": "Language",
}


def _numbered(fields: list[FormField]) -> list[FormField]:
    """Each entry's fields under "Work Experience 2" and the like, by the entry's place on the
    page: CVS ids its entries 6, 15 and so on, and heads them with no number at all."""
    seen: dict[str, list[str]] = {}
    for f in fields:
        if found := _ENTRY_ID.search(f.key):
            ids = seen.setdefault(found.group(1), [])
            if found.group(2) not in ids:
                ids.append(found.group(2))
    numbered: list[FormField] = []
    for f in fields:
        if found := _ENTRY_ID.search(f.key):
            place = seen[found.group(1)].index(found.group(2)) + 1
            section = f"{_ENTRY_NAMES[found.group(1)]} {place}"
            numbered.append(f.model_copy(update={"section": section}))
        else:
            numbered.append(f)
    return numbered


@dataclass(frozen=True, slots=True)
class Login:
    tenant: str
    email: str
    password: str = field(repr=False)
    # Teky signed in with it before, or Workday confirmed its email: sign in, don't create.
    known: bool
    created_at: datetime


class Accounts(Protocol):
    """Where the accounts Teky makes on Workday tenants are kept (services.ats_accounts)."""

    async def login(self, tenant: str) -> Login: ...

    async def verified(self, tenant: str) -> None: ...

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


def _date_text(value: str, parts: Sequence[str]) -> str:
    """The answer in the boxes Workday shows, like "05/2026" for a month and a year."""
    value = value.strip()
    day: int | None = None
    if match := re.fullmatch(r"(\d{4})-(\d{1,2})(?:-(\d{1,2}))?", value):
        year, month = int(match[1]), int(match[2])
        day = int(match[3]) if match[3] else None
    elif match := re.fullmatch(r"(\d{1,2})/(?:(\d{1,2})/)?(\d{4})", value):
        month, year = int(match[1]), int(match[3])
        day = int(match[2]) if match[2] else None
    elif match := re.fullmatch(r"(\d{4})", value):
        month, year = 1, int(match[1])
    else:
        try:
            parsed = datetime.strptime(value.replace(",", ""), "%B %d %Y").date()
        except ValueError:
            try:
                parsed = datetime.strptime(value, "%B %Y").date()
            except ValueError as exc:
                raise FillError(f"{value!r} isn't a date Workday's boxes can take") from exc
        else:
            day = parsed.day
        year, month = parsed.year, parsed.month
    try:
        date(year, month, day or 1)
    except ValueError as exc:
        raise FillError(f"{value!r} isn't a real date") from exc
    pieces = {"Month": f"{month:02d}", "Day": f"{day:02d}" if day else None, "Year": f"{year}"}
    out = [pieces.get(p) for p in parts]
    if any(p is None for p in out):
        raise FillError(f"{value!r} has no day for Workday's day box")
    return "/".join(p for p in out if p)


@dataclass
class WorkdayAdapter(GenericAdapter):
    name: ClassVar[str] = "workday"
    steps: ClassVar[bool] = True
    search_on_enter: ClassVar[bool] = True
    partial_lists: ClassVar[bool] = True
    # Without a store Teky can't make or use an account, and stops at Workday's sign-in.
    accounts: Accounts | None = None
    page_timeout_ms: float = 30_000
    _entry: str = field(default="", init=False, repr=False)
    _waiting: EmailCheck | None = field(default=None, init=False, repr=False)
    _problem: str | None = field(default=None, init=False, repr=False)
    _kept: set[str] = field(default_factory=set, init=False, repr=False)
    _refreshed: bool = field(default=False, init=False, repr=False)

    @classmethod
    def matches(cls, url: str) -> bool:
        host = (urlsplit(url).hostname or "").lower()
        return any(host == d or host.endswith(f".{d}") for d in WORKDAY_HOSTS)

    async def open(self, page: Page, url: str) -> None:
        self._entry, self._waiting, self._problem = url, None, None
        self._refreshed = False
        if await self._enter(page):
            await self._sign_in(page)

    async def _enter(self, page: Page) -> bool:
        """From the posting to the application's first page, whether that asks to sign in or
        not; False when the posting stops it first."""
        await self._goto(page, self.application_url(self._entry))
        apply, manual = page.locator(_APPLY), page.locator(_MANUAL)
        inside = page.locator(_AUTH).or_(page.locator(_STEP))
        stopped = page.get_by_text(CLOSED_POSTING).or_(page.get_by_text(_APPLIED_WORDS))
        if not await self._wait_for(apply.or_(manual).or_(inside).or_(stopped)):
            return False
        if await apply.count() and not await inside.count():
            await self.pace()
            await apply.first.click()
            if not await self._wait_for(manual.or_(inside).or_(stopped)):
                return False
        if await manual.count():
            await self.pace()
            await manual.first.click()
            if not await self._wait_for(inside):
                return False
        if await self._at_sign_in_step(page):
            # The progress bar is drawn a few seconds before the sign-in box under it.
            await self._wait_for(page.locator(_AUTH))
        return True

    async def _wait_for(self, target: Locator) -> bool:
        try:
            await target.first.wait_for(timeout=self.page_timeout_ms)
        except PlaywrightError:
            return False
        return True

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
            if state == "exists":
                # Made on an earlier run that never got as far as signing in.
                state = await self._with_password(page, login)
            if state == OWN_SIGN_IN:
                # Where CVS sends a new account: its own sign-in page, out of the application.
                state = await self._sign_in_on_own_page(page, login)
            await self._note(page, "answer")
        if state == LEFT:
            # Signed in, but on Workday's home page rather than the job's.
            state = "in" if await self._back_to_application(page) else "Workday asked again"
        if state == "in":
            await self.accounts.used(login.tenant)
        elif state == "verify":
            self._waiting = EmailCheck(tenant=login.tenant, since=login.created_at)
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
        return await self._auth_outcome(page)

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

    async def _auth_outcome(self, page: Page) -> str:
        # A page stuck mid-navigation never answers a check, so the wait as a whole is bounded.
        try:
            async with asyncio.timeout(self.page_timeout_ms / 1000 + 5):
                state = await self._await_auth(page)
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

    async def _await_auth(self, page: Page) -> str:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.page_timeout_ms / 1000
        gone_since: float | None = None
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
            if loop.time() >= deadline:
                return NO_ANSWER
            await asyncio.sleep(0.25)
        # Signed in either way; if the first page never finishes drawing, fields() says so.
        with contextlib.suppress(StepError, PlaywrightError):
            if await self._on_step(page):
                await self._step_ready(page)
        return "in"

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
            if proof.startswith(("http://", "https://")):
                # Only a link back to the tenant's own site is followed.
                if tenant_key(proof).split("/")[0] != check.tenant.split("/")[0]:
                    raise FillError("the emailed link doesn't go to the company's Workday site")
                await self._goto(page, proof)
                await page.wait_for_load_state("load")
            else:
                box = page.locator(_CODE_BOX)
                if not await box.count():
                    raise FillError("Workday shows no box for the emailed code")
                await self._type(page, _CODE_BOX, proof)
                await self._press(page, f"{_AUTH} button[type=submit]")
                await page.wait_for_load_state("load")
            # The app sends the proof on only after the page has loaded; leaving first loses it.
            with contextlib.suppress(PlaywrightError):
                await page.wait_for_load_state("networkidle", timeout=self.page_timeout_ms)
            await self.accounts.verified(check.tenant)
            # Signing in again also moves off the link's page, which has its token in the URL.
            await self.open(page, self._entry)

    async def _on_step(self, page: Page) -> bool:
        # Read in one go: Workday can swap the whole page between two separate looks at it.
        seen = await page.evaluate(_STEP_NOW_JS)
        if seen["title"] is None or seen["auth"]:
            return False
        return not _SIGN_IN_STEP.search(clean(seen["title"]))

    async def _step_ready(self, page: Page) -> None:
        """Waits for the page under the progress bar, which Workday draws seconds after it:
        until then an empty page would read as one with no questions and no Next button."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.page_timeout_ms / 1000
        while True:
            with contextlib.suppress(PlaywrightError):
                if await page.locator(_SUBMIT).count() and not await page.locator(_LOADING).count():
                    return
                if await page.get_by_text(_WENT_WRONG).count():
                    await self._refresh(page)
                    deadline = loop.time() + self.page_timeout_ms / 1000
                    continue
            if loop.time() >= deadline:
                title = "its page"
                with contextlib.suppress(PlaywrightError):
                    title = await self._step_title(page)
                raise StepError(f"Workday never finished drawing {title}")
            await asyncio.sleep(0.25)

    async def add_entries(self, page: Page, wanted: Mapping[str, int]) -> list[str]:
        """My Experience's sections start empty, an Add button each: one click per job, school
        or language, so every entry the resume has gets a form of its own."""
        if not await self._on_step(page):
            return []
        short: list[str] = []
        for section in await self._sections(page, list(wanted)):
            need = wanted[section["name"]]
            have = section["entries"]
            while have < need:
                group = page.locator(f'[role=group][aria-labelledby="{section["id"]}"]')
                add = group.locator(_ADD).first
                if not await add.count():
                    break
                await self.pace()
                await add.click()
                have = await self._entries_after(page, section, have)
                if have is None:
                    break
            if (have or 0) < need:
                short.append(f"{section['name']} has {have or 0} of the {need} on the resume")
        return short

    async def _sections(self, page: Page, names: list[str]) -> list[dict[str, Any]]:
        found: list[dict[str, Any]] = await page.evaluate(_SECTIONS_JS, names)
        return found

    async def _entries_after(self, page: Page, section: dict[str, Any], had: int) -> int | None:
        """The section's entries once the one just added is drawn; None if it never is."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.page_timeout_ms / 1000
        while loop.time() < deadline:
            now = {s["id"]: s["entries"] for s in await self._sections(page, [section["name"]])}
            if now.get(section["id"], 0) > had:
                return int(now[section["id"]])
            await asyncio.sleep(0.25)
        return None

    async def _refresh(self, page: Page) -> None:
        # Workday's own hiccup, which asks to be refreshed; once per run, and no more.
        if self._refreshed:
            raise StepError("Workday said something went wrong, even after a refresh")
        self._refreshed = True
        log.info("apply.workday_refresh")
        await self.pace()
        await page.reload(wait_until="load")

    async def _at_sign_in_step(self, page: Page) -> bool:
        if not await page.locator(_STEP).count():
            return False
        return bool(_SIGN_IN_STEP.search(await self._step_title(page)))

    async def _step_title(self, page: Page) -> str:
        return clean(await page.locator(_STEP).first.evaluate(_STEP_TITLE_JS))

    async def _at_review(self, page: Page) -> bool:
        if not await self._on_step(page):
            return False
        if _REVIEW_TITLE.search(await self._step_title(page)):
            return True
        buttons = [clean(t) for t in await page.locator(_SUBMIT).all_inner_texts()]
        return any(_SUBMIT_TEXT.search(t) for t in buttons)

    async def detect_blockers(self, page: Page) -> list[str]:
        signals = await read_signals(page)
        blockers = await self._common_blockers(page, signals)
        if await page.evaluate(_SAYS_JS, _APPLIED_WORDS.pattern):
            blockers.append(ALREADY_APPLIED)
        if await page.locator(_AUTH).count():
            if self.accounts is None:
                blockers.append(WORKDAY_ACCOUNT)
            elif self._waiting is not None:
                blockers.append(VERIFY_EMAIL)
            elif not signals.captcha:
                blockers.append(self._problem or SIGN_IN_FAILED)
        elif not blockers and not await self._on_step(page):
            blockers.append("Workday didn't open its application form")
        return blockers

    async def new_fields(self, page: Page, known: Collection[str]) -> list[FormField]:
        return await self._read_again(page, known)

    async def fields(self, page: Page) -> list[FormField]:
        if not await self._on_step(page):
            return []
        await self._step_ready(page)
        step = await self._step_title(page)
        found: list[FormField] = []
        for item in await extract_fields(page, probe_within=_FLOW):
            try:
                where = await page.locator(item.key).first.evaluate(_WHERE_JS, timeout=2000)
            except PlaywrightError:
                # Opening the dropdowns can redraw a section under new ids; the next look at
                # the page finds the box again.
                continue
            if where["outside"]:
                continue
            label = item.label
            if item.kind == "file" and not re.search(r"resume|cv|cover", label, re.IGNORECASE):
                # Workday's upload box is labelled "Select files"; its section says what for.
                label = item.section or label
            key = f"{step}{STEP_SEPARATOR}{_stable(item.key, where)}"
            if where["entry"] and item.current_value:
                self._kept.add(key)
            found.append(
                item.model_copy(
                    update={"key": key, "label": label, "section": item.section or step}
                )
            )
        return _numbered(found)

    async def _current(self, page: Page) -> dict[str, str | list[str] | None]:
        # Keyed the way fields() keys them, so a box with a random id is read back too.
        found = await extract_fields(page, probe=False)
        by_id = [f.key for f in found if f.key.startswith("#") and "--" not in f.key]
        # One look, without waiting: a box redrawn under a new id is just left out.
        where = await page.evaluate(_WHERE_ALL_JS, by_id)
        return {
            _stable(f.key, where[f.key]) if f.key in where else f.key: f.current_value
            for f in found
        }

    def kept(self, field: FormField) -> bool:
        return field.key in self._kept

    async def fill(
        self,
        page: Page,
        answers: Sequence[Answer],
        files: Documents,
        *,
        fields: Sequence[FormField] | None = None,
        exact: bool = False,
    ) -> FillReport:
        """Fills the page on screen with the answers given for it; the rest wait their turn."""
        if not await self._on_step(page):
            return FillReport(fields=[])
        prefix = f"{await self._step_title(page)}{STEP_SEPARATOR}"
        if fields is None:
            fields = await self.fields(page)
        here = [
            f.model_copy(update={"key": f.key.removeprefix(prefix)})
            for f in fields
            if f.key.startswith(prefix)
        ]
        mine = [
            a.model_copy(update={"field_key": a.field_key.removeprefix(prefix)})
            for a in answers
            if a.field_key.startswith(prefix)
        ]
        report = await super().fill(page, mine, files, fields=here, exact=exact)
        return FillReport(
            fields=[f.model_copy(update={"field_key": prefix + f.field_key}) for f in report.fields]
        )

    async def _fill_one(
        self,
        page: Page,
        field: FormField,
        answer: Answer,
        files: Documents,
        current: str | list[str] | None,
        *,
        exact: bool = False,
    ) -> str | list[str]:
        if field.kind == "date" and await self._split_date(page, field):
            if not isinstance(answer.value, str):
                raise FillError("a date takes text")
            return await self._fill_date(page, field, answer.value, current)
        # Several answers, like skills, pass over those already picked themselves.
        one = not (isinstance(answer.value, list) and len(answer.value) > 1)
        if field.kind == "combobox" and field.options and isinstance(current, list) and one:
            # A pick already made stays: picking it again in a multi-select takes it back off.
            if not isinstance(answer.value, str | list):
                raise FillError(f"a {field.kind} field can't take a document")
            option = option_for(field, first_choice(answer.value), exact=exact, partial=True)
            if [clean(c) for c in current] == [option]:
                return option
        return await super()._fill_one(page, field, answer, files, current, exact=exact)

    async def _split_date(self, page: Page, field: FormField) -> bool:
        where = await page.locator(field.key).first.evaluate(_WHERE_JS)
        return bool(where["split_date"])

    async def _fill_date(
        self, page: Page, field: FormField, value: str, current: str | list[str] | None
    ) -> str:
        boxes = page.locator(field.key).first.locator(_DATE_PARTS)
        names = [
            (await boxes.nth(i).get_attribute("data-automation-id") or "")
            .removeprefix("dateSection")
            .removesuffix("-input")
            for i in range(await boxes.count())
        ]
        text = _date_text(value, names)
        if isinstance(current, str) and _padded(current) == text:
            return text
        for index, part in enumerate(text.split("/")):
            box = boxes.nth(index)
            # CVS keeps the real boxes clipped out of sight under the ones it draws, where no
            # click lands; typing into the box a click would have focused does the same.
            await box.focus()
            await box.press("ControlOrMeta+a")
            await box.press_sequentially(part, delay=60)
        return text

    async def _read_back(
        self, page: Page, field: FormField, current: str | list[str] | None
    ) -> str | list[str] | None:
        if field.kind == "date" and await self._split_date(page, field):
            return _padded(current) if isinstance(current, str) else None
        if field.kind == "file" and current is None:
            # Workday empties the input once the file is up and lists it by name instead.
            shown = page.locator(_UPLOADED_NAME)
            if not await shown.count():
                shown = page.locator(_UPLOADED)
            if await shown.count():
                return clean(await shown.first.inner_text()) or None
        return await super()._read_back(page, field, current)

    async def _attach(self, page: Page, field: FormField, path: Path) -> str:
        # A draft from an earlier visit keeps its upload; a second copy would sit beside it.
        if await page.locator(_UPLOADED).filter(has_text=path.name).count():
            return path.name
        await page.locator(field.key).set_input_files(path)
        with contextlib.suppress(PlaywrightError):
            await (
                page.locator(_UPLOADED)
                .filter(has_text=path.name)
                .first.wait_for(timeout=self.settle_ms)
            )
        return path.name

    async def upload_shown(self, page: Page, field: FormField, filename: str) -> bool:
        shown = page.locator(_UPLOADED)
        if not await shown.count():
            return True
        return bool(await shown.filter(has_text=filename).count())

    async def _pick(self, page: Page, control: Locator, option: str) -> None:
        await super()._pick(page, control, option)
        # Multi-select prompts stay open after a pick, over the fields below them.
        await close_menus(page, self.settle_ms)

    async def next_step(self, page: Page) -> bool:
        if not await self._on_step(page):
            return False
        await self._step_ready(page)
        if await self._at_review(page):
            return False
        button = page.locator(_NEXT)
        if not await button.count():
            return False
        title = await self._step_title(page)
        text = clean(await button.first.inner_text())
        if not _CONTINUE_TEXT.fullmatch(text):
            raise StepError(f"Workday's button on {title} says {text!r}, so Teky left it alone")
        await self.pace()
        await button.first.click()
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.page_timeout_ms / 1000
        while loop.time() < deadline:
            await asyncio.sleep(0.25)
            with contextlib.suppress(PlaywrightError):
                if await self._on_step(page) and await self._step_title(page) != title:
                    await self._step_ready(page)
                    with contextlib.suppress(PlaywrightError):
                        await page.wait_for_load_state("networkidle", timeout=self.settle_ms)
                    return True
                errors = [clean(t) for t in await page.locator(_STEP_ERRORS).all_inner_texts()]
                if errors:
                    raise StepError(f"Workday kept {title}: {'; '.join(errors)}"[:500])
        raise StepError(f"Workday didn't move on from {title}")

    async def submit(self, page: Page, *, after_code: bool = False) -> SubmitResult:
        if not await self._at_review(page):
            return SubmitResult(confirmed=False, url=page.url, clicked=False, blocker=NOT_AT_REVIEW)
        buttons = page.locator(_SUBMIT)
        texts = [clean(t) for t in await buttons.all_inner_texts()]
        hits = [i for i, t in enumerate(texts) if _SUBMIT_TEXT.search(t)]
        if len(hits) != 1:
            blocker = f"no single clear submit button (found {texts})"
            return SubmitResult(confirmed=False, url=page.url, clicked=False, blocker=blocker)
        await buttons.nth(hits[0]).click()
        return await self._outcome(page)

    async def confirmed(self, page: Page) -> bool:
        # Pages of the wizard can thank the candidate for their interest; only a page outside
        # it says the application went in.
        if await page.locator(_STEP).count():
            return False
        text = await page.locator("body").inner_text()
        # Workday shows "Application Submitted", or goes back to the candidate's home page
        # with the application listed under My Applications. That heading alone isn't taken:
        # a signed-in page's menu can have it too.
        return bool(
            (await read_signals(page)).confirmation
            or _SUBMITTED_WORDS.search(text)
            or "/userHome" in page.url
        )

    async def _confirmation_text(self, page: Page) -> str | None:
        lines = matching_lines(await page.locator("body").inner_text(), CONFIRMATION)
        if lines:
            return lines
        return _summary(await page.locator("body").inner_text())


def _padded(date: str) -> str:
    # CVS shows a month typed as "05" as "5" once focus leaves it.
    return "/".join(p.zfill(2) if p.isdigit() else p for p in date.split("/"))


def _summary(text: str) -> str | None:
    return matching_lines(text, _SUBMITTED_WORDS)
