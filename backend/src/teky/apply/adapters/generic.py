import asyncio
import contextlib
import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import ClassVar
from urllib.parse import parse_qs, urlsplit

import structlog
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Locator, Page, Response

from teky.apply.adapters import workday_account
from teky.apply.adapters.base import (
    CAPTCHA_AFTER_SUBMIT,
    CODE_REQUESTED,
    GONE,
    POSTING_CLOSED,
    SERVER_ERROR,
    SITE_DOWN,
    TEXT_KINDS,
    EmailCheck,
    FieldFill,
    FillError,
    FillReport,
    Pace,
    SubmitResult,
    status,
)
from teky.apply.adapters.choices import (
    all_choices,
    first_choice,
    matching_lines,
    menu_for,
    option_control,
    option_for,
    same_value,
    scrolled_to,
    set_checked,
)
from teky.apply.answers import US_STATES
from teky.apply.answers.source import FALLBACK_SOURCES, asks_source, own_site_choice
from teky.apply.browser import pause, untraced
from teky.apply.entries import Job, School
from teky.apply.escalation import CONFIRMATION, PageSignals, read_signals
from teky.apply.form import (
    SITE_WIDGET_JS,
    SUBMITS_JS,
    FormField,
    clean,
    close_menus,
    extract_fields,
)
from teky.apply.sheet import (
    PATH,
    Answer,
    Documents,
    FileRef,
    equal_option,
    is_placeholder,
    norm,
    pick_option,
    school_option,
)
from teky.ats import successfactors

log = structlog.get_logger()

# react-select's "Loading..." row under any class prefix, or a list marked busy.
_LOADING = "[class*='menu-notice--loading'], [aria-busy=true]"

_ISO_DAY = re.compile(r"\d{4}-\d{2}-\d{2}")
_YES = frozenset({"yes", "true", "y", "i agree", "agree", "checked"})
_SUBMIT_MARK = "data-teky-submit"
_NOTHING_FOUND = re.compile(r"^\s*no (items|results|matches)", re.IGNORECASE)
# A menu choice that opens another list instead of being chosen, as Workday draws it.
_MORE = '.wd-icon-chevron-right-small, [data-uxi-multiselectlistitem-hassidecharm="true"]'


class _DeadEnd(FillError):
    """The list under a menu's first pick holds nothing the source rule may honestly take;
    `above` is the list that pick was in, to try another row of."""

    def __init__(self, message: str, taken: str, above: list[str]) -> None:
        super().__init__(message)
        self.taken = taken
        self.above = above


# Marks the one button that would send the application, if there is exactly one. Buttons that
# open file pickers, toggle dropdowns or pick Yes/No are type=button, so they don't count.
_FIND_SUBMIT_JS = """([mark, words]) => {
  const shown = (el) => el.checkVisibility({ visibilityProperty: true }) && !el.disabled;
  const pattern = new RegExp(words, "i");
  const text = (el) => (el.innerText || el.value || el.getAttribute("aria-label") || "").trim();
  const typed = [...document.querySelectorAll(
    "form button[type=submit], form input[type=submit], form button:not([type])"
  )];
  const named = [...document.querySelectorAll("button, input[type=submit], [role=button]")]
    .filter((el) => pattern.test(text(el)));
  const found = [...new Set([...typed, ...named])].filter(shown);
  document.querySelectorAll(`[${mark}]`).forEach((el) => el.removeAttribute(mark));
  if (found.length === 1) found[0].setAttribute(mark, "");
  return found.map(text);
}"""
_SUBMIT_WORDS = r"^(submit|send)( (my|your))?( application)?$|^apply( now)?$"
_APPLY_WORDS = r"^\s*apply( now| for this (job|position|role))?\s*$"
_APPLY_MARK = "data-teky-apply"
_DIAL_CODE = re.compile(r"\+\d{1,4}")
_PLAIN_NUMBER = re.compile(r"\d+")
# Playwright won't type text into type=number, so this is asked before filling.
_TAKES_NUMBERS_JS = "el => el.type === 'number' || ['numeric', 'decimal'].includes(el.inputMode)"


def _pick_place(options: Sequence[str], value: str, city: str) -> str | None:
    """What a location menu may call "City, ST": menus spell the state out, and several states
    have a town with the same name."""
    code = value.rsplit(",", 1)[-1].strip().upper()
    if "," in value and code in US_STATES:
        # Not by spelling: "Fort Smith, Kansas" is one letter off "Fort Smith, Arkansas".
        spelled = pick_option(options, [value, f"{city}, {US_STATES[code]}", city], close=False)
        if spelled is not None:
            return spelled
    return pick_option(options, [value, city])


# Marks the "Apply" control that opens the form, if it can't be the one that sends it: a real
# link, or a button outside any form on a page with nothing to fill in yet. An "Apply" button
# on a form is usually that form's submit. Postings often repeat the control at the top and
# bottom, so copies of one (links to the same page, or buttons with the same words) count once.
_FIND_APPLY_JS = """([mark, words]) => {
  const siteWidget = __SITE_WIDGET__;
  const shown = (el) => el.checkVisibility({ visibilityProperty: true }) && !el.disabled;
  const pattern = new RegExp(words, "i");
  const text = (el) => (el.innerText || el.getAttribute("aria-label") || "").trim();
  document.querySelectorAll(`[${mark}]`).forEach((el) => el.removeAttribute(mark));
  const found = [...document.querySelectorAll("a[href], button, [role=button], [role=link]")]
    .filter((el) => shown(el) && pattern.test(text(el)));
  if (!found.length) return false;
  // A menu of ways to apply (one may be LinkedIn) is a choice for the person, not Teky.
  const menu = (el) => /^(true|menu)$/i.test(el.getAttribute("aria-haspopup") || "");
  if (found.some(menu)) return false;
  const link = (el) =>
    el.tagName === "A" && !/^\\s*(javascript:|#)/i.test(el.getAttribute("href"));
  const same = (el) => link(el) === link(found[0]) && (link(el)
    ? el.href === found[0].href
    : text(el).toLowerCase() === text(found[0]).toLowerCase());
  if (!found.every(same)) return false;
  const fillable = [...document.querySelectorAll(
    "input:not([type=hidden], [type=submit], [type=button], [type=reset], [type=image]), " +
      "select, textarea, [role=combobox], [contenteditable=true]"
  )].some((c) => shown(c) && !siteWidget(c));
  const [el] = found;
  if (!link(el) && (fillable || found.some((b) => b.closest("form") || b.form))) return false;
  el.setAttribute(mark, "");
  return true;
}""".replace("__SITE_WIDGET__", SITE_WIDGET_JS)
# Whether any of the given controls is more than the site's own search or alerts.
_NOT_ALL_SITE_WIDGETS_JS = """(els) => {
  const siteWidget = __SITE_WIDGET__;
  return els.some((el) => !siteWidget(el));
}""".replace("__SITE_WIDGET__", SITE_WIDGET_JS)
# The posting ids of the page's links, outside its header, footer and menus: `gh_jid`, or the last
# run of five or more digits in the path. [whether any link names the asked id, how many distinct
# ids the page's links to its own site name]; review or social links elsewhere carry ids too.
_LINKED_POSTING_IDS_JS = """(links, asked) => {
  const chrome = "header, footer, nav, [role=banner], [role=contentinfo], [role=navigation]";
  const ids = new Set();
  let linked = false;
  for (const a of links) {
    if (a.closest(chrome)) continue;
    try {
      const url = new URL(a.href, location.href);
      const id = url.searchParams.get("gh_jid") || (url.pathname.match(/\\d{5,}/g) || []).pop();
      if (id === asked) linked = true;
      else if (id && url.host === location.host) ids.add(id);
    } catch (_) {}
  }
  return [linked, ids.size];
}"""
_POSTING_ID = re.compile(r"\d{5,}")


def _id_in_url(url: str) -> str | None:
    parts = urlsplit(url)
    if ids := parse_qs(parts.query).get("gh_jid"):
        return ids[0]
    found = _POSTING_ID.findall(parts.path)
    return found[-1] if found else None


# A notice laid over the page ("Welcome to our new careers site!") takes every click meant for
# what's under it. Only a dialog with nothing to fill in is closed, and only by its own close
# control, so no choice is ever made for the user.
_NOTICE_MARK = "data-teky-close"
_CLOSE_NOTICE_JS = """(mark) => {
  const shown = (el) => el.checkVisibility({ visibilityProperty: true });
  document.querySelectorAll(`[${mark}]`).forEach((el) => el.removeAttribute(mark));
  const fields =
    "input:not([type=hidden]), select, textarea, [contenteditable=true], [role=checkbox], " +
    "[role=radio], [role=switch], [role=combobox], [role=textbox], [role=listbox]";
  const overlays = "[role=dialog][aria-modal=true], [role=alertdialog], dialog[open]";
  const notices = [...document.querySelectorAll(overlays)].filter(
    (d) => shown(d) && !d.querySelector(fields),
  );
  // "Accept all" or "Save and close" decides something; only a bare close may be pressed.
  const choice = /\\b(accept|agree|allow|consent|continue|confirm|save|submit|apply|yes|ok)\\b/i;
  const closes = (el) => {
    if (!shown(el)) return false;
    const form = el.form || el.closest("form");
    const method = el.getAttribute("formmethod") || (form && form.getAttribute("method")) || "";
    if (form && method.toLowerCase() !== "dialog") return false;
    if (el.tagName === "A" && !/^\\s*(javascript:|#|$)/i.test(el.getAttribute("href") || "")) {
      return false;
    }
    const text = (el.innerText || "").trim();
    const label = (el.getAttribute("aria-label") || "").trim();
    const named = typeof el.className === "string" ? el.className : "";
    if (choice.test(`${text} ${label} ${el.getAttribute("title") || ""} ${named}`)) return false;
    if (text) return /^(\\u00d7|\\u2715|\\u2716|x|close|dismiss)$/i.test(text);
    if (label) {
      return /^(close|dismiss)( (dialog|modal|notice|window|message|banner|popup))?$/i.test(label);
    }
    return /close/i.test(named);
  };
  for (const notice of notices) {
    const close = [...notice.querySelectorAll("button, [role=button]")].find(closes);
    if (close) {
      close.setAttribute(mark, "");
      return true;
    }
  }
  return false;
}"""
SUCCESSFACTORS_SIGN_IN = (
    "SuccessFactors asks for a sign-in or a new account before its form, which Teky doesn't "
    "make; finish this one in your own browser"
)
# What boards show in place of the form once a posting is taken down or filled: a short line
# of its own, not a sentence in a description like "not accepting applications from agencies".
CLOSED_POSTING = re.compile(
    r"^[^\n]{0,60}\b(?:"
    r"(?:no longer|not) accepting applications(?! (?:from|by|via|through))"
    r"|(?:job|position|posting) (?:you requested was )?not found"
    r"|(?:job|position|posting) (?:is )?no longer (?:available|open|active|posted)"
    r"|(?:job|position|posting) you(?:['\u2019]re| are) looking for is no longer"
    r" (?:available|open|active|posted)"
    r"|(?:job|position) has (?:already )?been filled"
    r"|(?:job|position|posting) (?:has been|is) closed"
    r")\b[^\n]{0,40}$",
    re.IGNORECASE | re.MULTILINE,
)
# What a platform shows in place of every job while it is down. A line about a job is a closed
# posting instead ("This position is currently unavailable").
_NOT_ABOUT_A_JOB = r"^(?![^\n]*\b(?:job|position|posting|role|opening|vacancy)\b)[^\n]{0,60}\b(?:"
# Only in the title or a heading: in a job description it is about a perk ("Visa sponsorship is
# currently unavailable"), not the site.
SITE_UNAVAILABLE = re.compile(
    _NOT_ABOUT_A_JOB + r"is (?:currently|temporarily) unavailable)\b[^\n]{0,40}$",
    re.IGNORECASE | re.MULTILINE,
)
SITE_DOWN_PAGE = re.compile(
    _NOT_ABOUT_A_JOB + r"experiencing (?:a|an) (?:service interruption|outage)"
    r"|(?:undergoing|down for) (?:scheduled )?maintenance"
    r")\b[^\n]{0,40}$",
    re.IGNORECASE | re.MULTILINE,
)
SITE_HEADINGS = "h1, h2, h3"
# Boxes to fill in, not a site's search box. Ashby and others draw forms with no <form>.
_FORM_CONTROLS = ", ".join(
    f"{c}:not([type=search], [role=search] *, [type=hidden]):visible"
    for c in ("input", "textarea", "select")
)
FILLABLE = (
    "input:not([type=hidden], [type=submit], [type=button], [type=reset], [type=image]):visible,"
    " select:visible, textarea:visible"
)


@dataclass
class GenericAdapter:
    """Any form the generic extractor can read: a company's own careers page, or an ATS
    without an adapter of its own. The board adapters build on it."""

    pace: Pace = pause
    submit_timeout_s: float = 20.0
    # The boxes for a code the site emails before it takes the application, if it does that.
    code_selector: ClassVar[str | None] = None
    # How long the page gets to react to an action: type-ahead suggestions, an upload's name.
    settle_ms: float = 5000
    # Whether a dropdown's long list may hold more than the rows drawn when it was read.
    partial_lists: ClassVar[bool] = False

    name: ClassVar[str] = "generic"
    # The application form, waited for after opening the page.
    form_selector: ClassVar[str | None] = None
    submit_selector: ClassVar[str | None] = None
    steps: ClassVar[bool] = False
    # Whether a type-ahead box only searches once Enter is pressed.
    search_on_enter: ClassVar[bool] = False
    # How long a page drawn by its scripts gets to show its form after it has loaded.
    form_timeout_ms: ClassVar[float] = 10_000
    # How long a form gets to draw after a down sign ended the wait without one.
    down_grace_ms: ClassVar[float] = 3_000

    # The posting id in the link that was opened, if it names one, and where that link landed.
    _posting_id: str | None = field(default=None, init=False, repr=False)
    _landed: str | None = field(default=None, init=False, repr=False)

    @classmethod
    def matches(cls, url: str) -> bool:
        return True

    def application_url(self, url: str) -> str:
        return url

    async def open(self, page: Page, url: str) -> None:
        await self._goto(page, self.application_url(url))
        if self.form_selector:
            # An error or outage page never grows the form; detect_blockers reports why.
            if not await self._answered_error(page):
                await self._wait_for_form(page, page.locator(self.form_selector))
            return
        await page.wait_for_load_state("load")
        await self._drawn(page)
        await self._close_notices(page)
        boxes = page.locator("form input:visible, form textarea:visible")
        if await boxes.evaluate_all(_NOT_ALL_SITE_WIDGETS_JS):
            return
        await self._follow_apply(page)

    async def _answered_error(self, page: Page) -> bool:
        return await status(page) >= 400

    async def _drawn(self, page: Page) -> None:
        """Waits for the page to show something to act on: a form, the posting closed, a
        login, or an Apply control. Many careers pages only draw these from script."""
        with contextlib.suppress(PlaywrightError):
            await self._signs_of_a_form(page).first.wait_for(timeout=self.form_timeout_ms)

    def _signs_of_a_form(self, page: Page) -> Locator:
        return (
            page.locator(_FORM_CONTROLS)
            .or_(page.locator("input[type=password]:visible"))
            .or_(page.get_by_text(CLOSED_POSTING))
            .or_(page.get_by_role("link", name=re.compile(_APPLY_WORDS, re.IGNORECASE)))
            .or_(page.get_by_role("button", name=re.compile(_APPLY_WORDS, re.IGNORECASE)))
            .or_(page.locator(workday_account.SIGN_IN))
        )

    async def _goto(self, page: Page, url: str) -> Response | None:
        # The URL came from an email or a scraped page; file: or javascript: must never load.
        if urlsplit(url).scheme not in ("http", "https"):
            raise ValueError(f"refusing to open {url!r}: not an http(s) URL")
        self._posting_id = _id_in_url(url)
        response = await page.goto(url, wait_until="domcontentloaded")
        self._landed = page.url
        return response

    async def _follow_apply(self, page: Page) -> None:
        """A careers page that hides the form behind a single "Apply" link or button. Opening
        must never send anything, so a control that might be a submit is left alone."""
        await self._close_notices(page)
        if await page.evaluate(_FIND_APPLY_JS, [_APPLY_MARK, _APPLY_WORDS]):
            control = page.locator(f"[{_APPLY_MARK}]")
            if not await self._may_follow(control):
                return
            await control.click()
            await page.wait_for_load_state("load")
            await self._drawn(page)
            await self._close_notices(page)

    async def _may_follow(self, control: Locator) -> bool:
        return True

    async def _close_notices(self, page: Page) -> None:
        # A few at most; a page that keeps opening them isn't one to fight.
        for _ in range(3):
            if not await page.evaluate(_CLOSE_NOTICE_JS, _NOTICE_MARK):
                return
            close = page.locator(f"[{_NOTICE_MARK}]")
            with contextlib.suppress(PlaywrightError):
                await close.click(timeout=5000)
                await close.wait_for(state="hidden", timeout=5000)

    async def fields(self, page: Page) -> list[FormField]:
        return await extract_fields(page)

    async def new_fields(self, page: Page, known: Collection[str]) -> list[FormField]:
        return []

    async def _read_again(self, page: Page, known: Collection[str]) -> list[FormField]:
        return [f for f in await self.fields(page) if f.key not in known]

    async def detect_blockers(self, page: Page) -> list[str]:
        signals = await read_signals(page)
        blockers = await self._common_blockers(page, signals)
        if await page.locator(workday_account.SIGN_IN).count():
            blockers.append(workday_account.WORKDAY_ACCOUNT)
        elif signals.login_wall and POSTING_CLOSED not in blockers:
            blockers.append("the form wants a login or a new account")
        elif not blockers and await self._successfactors_posting(page):
            blockers.append(SUCCESSFACTORS_SIGN_IN)
        return blockers

    async def _successfactors_posting(self, page: Page) -> bool:
        # A SuccessFactors career site on the employer's own domain shows only the posting;
        # its Apply leads to the SuccessFactors candidate sign-in.
        if await self._form_shown(page):
            return False
        with contextlib.suppress(PlaywrightError):
            return successfactors.site_host(page.url, await page.content()) is not None
        return False

    async def _common_blockers(self, page: Page, signals: PageSignals) -> list[str]:
        """What stops any site's form: a CAPTCHA to solve, the posting closed, a server error,
        or the site saying it is down."""
        blockers = [f"{signals.captcha} challenge"] if signals.captcha else []
        if await self._closed(page):
            blockers.append(POSTING_CLOSED)
        elif (
            not signals.captcha
            and (code := await status(page)) >= 500
            and not await self._form_shown(page)
        ):
            blockers.append(SERVER_ERROR.format(status=code))
        elif not signals.captcha and await self._says_down(page):
            blockers.append(SITE_DOWN)
        return blockers

    async def _says_down(self, page: Page) -> bool:
        return not await self._form_shown(page) and bool(
            SITE_DOWN_PAGE.search(await page.locator("body").inner_text())
            or SITE_UNAVAILABLE.search(await page.title())
            or await page.locator(SITE_HEADINGS, has_text=SITE_UNAVAILABLE).count()
        )

    def _down_signs(self, page: Page) -> Locator:
        return (
            page.get_by_text(SITE_DOWN_PAGE)
            .or_(page.locator(SITE_HEADINGS, has_text=SITE_UNAVAILABLE))
            .filter(visible=True)
        )

    async def _wait_for_form(
        self,
        page: Page,
        form: Locator,
        *,
        also: Locator | None = None,
        wait_ms: float | None = None,
    ) -> None:
        """Waits for the form (or `also`) or a sign that the site is down, whichever shows
        first. A script-drawn page can show a maintenance banner before its form, so a down
        sign alone gets a short grace for the form to draw."""
        if not SITE_UNAVAILABLE.search(await page.title()):
            ended = form.or_(also) if also else form
            await ended.or_(self._down_signs(page)).first.wait_for(
                state="attached", timeout=wait_ms
            )
        if not await form.count() and not (also and await also.count()):
            with contextlib.suppress(PlaywrightError):
                await form.first.wait_for(state="attached", timeout=self.down_grace_ms)

    async def _closed(self, page: Page) -> bool:
        # A form still on the page means the wording is about some other posting.
        if await self._form_shown(page):
            return False
        if await status(page) in GONE:
            return True
        if CLOSED_POSTING.search(await page.locator("body").inner_text()):
            return True
        # A dead job link lands on the site's job list: it links other postings, never this one.
        # A page reached past that landing (Apply, often onto another site) has ids of its own,
        # and a page whose path still names the id is the posting itself.
        if self._posting_id is None or page.url != self._landed:
            return False
        if self._posting_id in _POSTING_ID.findall(urlsplit(page.url).path):
            return False
        linked, others = await page.locator("a[href]").evaluate_all(
            _LINKED_POSTING_IDS_JS, self._posting_id
        )
        return not linked and others >= 3

    async def _form_shown(self, page: Page) -> bool:
        return bool(await page.locator(FILLABLE).evaluate_all(_NOT_ALL_SITE_WIDGETS_JS))

    async def fill(
        self,
        page: Page,
        answers: Sequence[Answer],
        files: Documents,
        *,
        fields: Sequence[FormField] | None = None,
        exact: bool = False,
    ) -> FillReport:
        """Puts every answer on the page, then reads each control back.

        Filling again with the same answers changes nothing, so a retry after a partial
        failure is safe. With `exact`, a choice is only made when the page offers the answer
        word for word, the way it was reviewed.
        """
        if fields is None:
            fields = await self.fields(page)
        by_key = {f.key: f for f in fields}
        current = await self._current(page)
        planned: list[tuple[FormField, str | list[str], str | None]] = []
        missing: list[FieldFill] = []
        for answer in answers:
            field = by_key.get(answer.field_key)
            if field is None:
                missing.append(
                    FieldFill(
                        field_key=answer.field_key,
                        label=answer.field_key,
                        expected=_wanted(answer.value),
                        error="the field isn't on the page",
                    )
                )
                continue
            try:
                target = await self._fill_one(
                    page, field, answer, files, current.get(field.key), exact=exact
                )
                planned.append((field, target, None))
            except (FillError, PlaywrightError, OSError) as exc:
                reason = str(exc).splitlines()[0]
                # The reason can quote the answer, so it stays in the report and out of logs.
                log.info("apply.fill_failed", field=field.key, error=type(exc).__name__)
                planned.append((field, _wanted(answer.value), reason))
            await self.pace()

        current = await self._current(page)
        results: list[FieldFill] = []
        for field, expected, fill_error in planned:
            actual = await self._read_back(page, field, current.get(field.key))
            error = fill_error
            if error is None and not same_value(field, expected, actual):
                error = f"shows {actual!r}"
            if (
                error is None
                and field.kind == "file"
                and isinstance(expected, str)
                and not await self.upload_shown(page, field, expected)
            ):
                error = f"the page doesn't show {expected} as attached"
            results.append(
                FieldFill(
                    field_key=field.key,
                    label=field.label,
                    kind=field.kind,
                    expected=expected,
                    actual=actual,
                    ok=error is None,
                    error=error,
                )
            )
        return FillReport(fields=results + missing)

    async def upload_shown(self, page: Page, field: FormField, filename: str) -> bool:
        """Whether the page itself acknowledges the attachment, beyond the input holding it."""
        return True

    async def submit(self, page: Page, *, after_code: bool = False) -> SubmitResult:
        button = await self._submit_button(page)
        if isinstance(button, str):
            return SubmitResult(confirmed=False, url=page.url, clicked=False, blocker=button)
        before = page.url
        await button.click()
        return await self._outcome(page, after_code=after_code, before=before)

    async def confirmed(self, page: Page) -> bool:
        return (await read_signals(page)).confirmation

    async def code_requested(self, page: Page) -> bool:
        if self.code_selector is None:
            return False
        try:
            return await page.locator(self.code_selector).first.is_visible()
        except PlaywrightError:
            return False

    async def enter_code(self, page: Page, code: str) -> None:
        """Types the emailed code the way a person would: one box per character when the site
        splits it, the whole code otherwise."""
        if self.code_selector is None:
            raise FillError("this site has no code to enter")
        async with untraced(page, code):
            boxes = page.locator(self.code_selector)
            count = await boxes.count()
            if count == len(code):
                for index, char in enumerate(code):
                    await boxes.nth(index).fill(char)
                    await self.pace()
            elif count >= 1:
                await boxes.first.press_sequentially(code, delay=120)
            else:
                raise FillError("the code boxes are gone")

    async def next_step(self, page: Page) -> bool:
        return False

    def kept(self, field: FormField) -> bool:
        return False

    async def uncover(self, page: Page, field: FormField) -> FormField | None:
        return None

    def use_resume(self, jobs: Sequence[Job], schools: Sequence[School]) -> None:
        return None

    async def add_entries(self, page: Page, wanted: Mapping[str, int]) -> list[str]:
        return []

    async def email_check(self, page: Page) -> EmailCheck | None:
        return None

    async def verify_email(self, page: Page, proof: str) -> None:
        raise FillError("this site has no email to confirm")

    async def resend_code(self, page: Page) -> datetime | None:
        return None

    async def _submit_button(self, page: Page) -> Locator | str:
        if self.submit_selector:
            button = page.locator(self.submit_selector)
            if await button.count() == 1:
                return button
        found: list[str] = await page.evaluate(_FIND_SUBMIT_JS, [_SUBMIT_MARK, _SUBMIT_WORDS])
        if len(found) != 1:
            names = ", ".join(repr(clean(n)) for n in found) or "none"
            return f"no single clear submit button (found {names})"
        return page.locator(f"[{_SUBMIT_MARK}]")

    async def _outcome(
        self, page: Page, *, after_code: bool = False, before: str | None = None
    ) -> SubmitResult:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.submit_timeout_s
        challenged = False
        while True:
            try:
                await page.wait_for_load_state()
                if await self.confirmed(page):
                    return SubmitResult(
                        confirmed=True,
                        confirmation_text=await self._confirmation_text(page),
                        url=page.url,
                    )
                challenged = (await read_signals(page)).captcha is not None
            except PlaywrightError:
                # The page navigated away mid-read; look again once it has settled.
                pass
            if not after_code and await self.code_requested(page):
                return SubmitResult(confirmed=False, url=page.url, blocker=CODE_REQUESTED)
            if loop.time() >= deadline:
                # Some ATSs only show their CAPTCHA once submit is clicked, and hold the form.
                blocker = CAPTCHA_AFTER_SUBMIT if challenged else None
                if after_code and await self.code_requested(page):
                    blocker = CODE_REQUESTED
                return SubmitResult(
                    confirmed=False,
                    url=page.url,
                    blocker=blocker,
                    form_held=await self._form_held(page, before),
                )
            await asyncio.sleep(0.25)

    async def _form_held(self, page: Page, before: str | None) -> bool:
        if before is None:
            return False
        try:
            return (
                page.url == before
                and await self._form_shown(page)
                and isinstance(await self._submit_button(page), Locator)
            )
        except PlaywrightError:
            return False

    async def _confirmation_text(self, page: Page) -> str | None:
        return await _confirmation(page)

    async def _current(self, page: Page) -> dict[str, str | list[str] | None]:
        return {f.key: f.current_value for f in await extract_fields(page, probe=False)}

    async def _read_back(
        self, page: Page, field: FormField, current: str | list[str] | None
    ) -> str | list[str] | None:
        if field.kind in TEXT_KINDS:
            # Exact, not whitespace-collapsed the way the extractor reports it.
            return await page.locator(field.key).input_value()
        if field.kind == "file":
            if current is None:
                shown = await self._upload_name(page, field)
                if shown is not None and await shown.count():
                    return clean(await shown.first.inner_text()) or None
            return current[0] if isinstance(current, list) and len(current) == 1 else current
        return current

    async def _upload_name(self, page: Page, field: FormField) -> Locator | None:
        """Where the page names an attached file, on sites that empty or drop the input once
        they have it."""
        return None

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
        """Sets one control and returns what it should then show."""
        value = answer.value
        if field.kind == "file":
            if not isinstance(value, FileRef):
                raise FillError("a file field needs a document, not text")
            path = getattr(files, value.kind) or value.path
            return await self._attach(page, field, Path(path))
        if isinstance(value, FileRef):
            raise FillError(f"a {field.kind} field can't take a document")

        if field.kind in TEXT_KINDS:
            text = _with_dial_code(
                field, value if isinstance(value, str) else ", ".join(value), current
            )
            control = page.locator(field.key)
            if (
                field.kind == "text"
                and _ISO_DAY.fullmatch(text)
                and await control.evaluate(
                    "el => !!el.closest('.react-datepicker__input-container')"
                )
            ):
                with contextlib.suppress(ValueError):
                    # react-datepicker reads an ISO day as UTC midnight, the day before in the
                    # US; a spelled-out day is read as local whatever the picker's format.
                    d = date.fromisoformat(text)
                    text = f"{d:%B} {d.day}, {d.year}"
            return await self._fill_text(control, text, answer.aliases)
        if field.kind == "checkbox":
            return await self._check(page, field, value, current, exact=exact)
        if answer.sole_row:
            rows = field.options or await self._menu_rows(page, field)
            row = check_sole_row(rows, answer.only_among)
            return await self._type_ahead(page, field, row, current, names=[row])
        if answer.only_among:
            # A refill reads the menu afresh, and it may have rows now that it lacked before.
            rows = field.options or await self._menu_rows(page, field)
            check_only_among(rows, answer.only_among)
        several = isinstance(value, list) and len(value) > 1
        if field.kind == "combobox" and (not field.options or several):
            # A school is taken only by a name it is known by, never a near spelling.
            names = (
                [first_choice(value), *([] if exact else answer.aliases)]
                if answer.exact_name
                else []
            )
            # A box that shows nothing until typed into may know the answer only by a spelling.
            spellings = [] if answer.exact_name or exact else answer.aliases
            return await self._type_ahead(
                page, field, value, current, names=names, aliases=spellings
            )

        return await self._fill_choice(page, field, answer, current, exact=exact)

    async def _menu_rows(self, page: Page, field: FormField) -> list[str]:
        """Opens the menu unsearched and reads every row: typing the answer to pick it would
        filter away rows it mustn't be chosen among."""
        control = page.locator(field.key)
        await close_menus(page, self.settle_ms)
        try:
            await self._open_menu(page, control)
            # Looked up again: react-select points at its list only once it's open.
            menu = await menu_for(page, control)
            await menu.locator("[role=option]").first.wait_for(timeout=self.settle_ms)
            return await all_choices(menu)
        except PlaywrightError:
            return []
        finally:
            await close_menus(page, self.settle_ms)

    async def _fill_text(self, control: Locator, text: str, aliases: Sequence[str]) -> str:
        """Types into a text box and returns what it should then show. A box that takes only a
        number gets the answer's plain figure, if it has one, in place of the text."""
        figure = next((a for a in aliases if _PLAIN_NUMBER.fullmatch(a)), None)
        shown = await control.input_value()
        if figure and shown == figure:
            return figure
        if figure and await control.evaluate(_TAKES_NUMBERS_JS):
            await control.fill(figure)
            return figure
        if shown != text:
            await control.fill(text)
            # A box that drops non-digits as you type fits the figure but not the text. Only
            # where the answer has one, so a phone box that drops formatting is left alone.
            if figure and await control.input_value() == re.sub(r"\D", "", text) != text:
                await control.fill(figure)
                return figure
        return text

    async def _fill_choice(
        self,
        page: Page,
        field: FormField,
        answer: Answer,
        current: str | list[str] | None,
        *,
        exact: bool,
    ) -> str:
        value = answer.value
        assert not isinstance(value, FileRef)
        wanted = first_choice(value)
        names = [] if exact else answer.aliases
        try:
            option = option_for(
                field,
                wanted,
                exact=exact,
                partial=self.partial_lists,
                names=names,
                equal=answer.exact_name,
            )
        except FillError as missed:
            # A list read off the page can be only its first page, the rest found by typing.
            if field.kind != "combobox" or PATH in wanted:
                raise
            # A reviewed answer saved off a typed row is taken back only as it was written.
            strict = exact and not answer.exact_name
            return await self._typed_pick(
                page, field, [wanted, *names], current, missed, strict=strict
            )
        if current == option:
            return option
        if field.kind == "select":
            await page.locator(field.key).select_option(label=option)
        elif field.kind == "radio":
            await self._choose(page, field, option)
        else:
            # A menu may offer other choices than the saved path; what it took is what shows.
            # Never on a refill: the page must hold what was reviewed, word for word.
            fallbacks = FALLBACK_SOURCES if asks_source(field) and not exact else ()
            option = await self._pick(page, page.locator(field.key), option, fallbacks)
        return option

    async def _attach(self, page: Page, field: FormField, path: Path) -> str:
        await page.locator(field.key).set_input_files(path)
        return path.name

    async def _check(
        self,
        page: Page,
        field: FormField,
        value: str | list[str],
        current: str | list[str] | None,
        *,
        exact: bool,
    ) -> list[str]:
        values = [value] if isinstance(value, str) else value
        if len(field.options) == 1 and not exact:
            # A lone "I agree" box answered with its own label or a plain yes.
            wanted = (
                [field.options[0]]
                if any(v == field.options[0] or v.strip().lower() in _YES for v in values)
                else []
            )
        else:
            wanted = [option_for(field, v, exact=exact) for v in values]
        if sorted(current or []) == sorted(wanted):
            return wanted
        for option in field.options:
            await set_checked(await option_control(page, field, option), option in wanted)
        return wanted

    async def _choose(self, page: Page, field: FormField, option: str) -> None:
        control = await option_control(page, field, option)
        if await control.evaluate(SUBMITS_JS):
            raise FillError("its buttons would send the form, so it's left to a person")
        if await control.evaluate("el => el.tagName") == "INPUT":
            await set_checked(control, True)
        else:
            # A row of buttons standing in for radios, the way Ashby draws Yes/No.
            await control.click()

    async def _pick(
        self, page: Page, control: Locator, option: str, fallbacks: Sequence[str] = ()
    ) -> str:
        if await control.evaluate(SUBMITS_JS):
            raise FillError("opening it would send the form, so it's left to a person")
        menu = await self._open_menu(page, control)
        try:
            try:
                return await self._walk(menu, option, fallbacks)
            except _DeadEnd as dead:
                other = pick_option(dead.above, ["Other"], close=False)
                if other is None or norm(other) == norm(dead.taken):
                    raise
                first_message = str(dead)
            # Reopened rather than stepped back: Workday's popup can ignore Escape, and its
            # back button isn't on every menu. Stepping back once, never twice.
            await close_menus(page, self.settle_ms)
            menu = await self._open_menu(page, control)
            try:
                return await self._walk(menu, other, fallbacks)
            except _DeadEnd as again:
                raise FillError(
                    f"{first_message}; {other!r} has none to take either: {again}"
                ) from None
        except (PlaywrightError, FillError):
            # Left open, the menu would sit over the next fields and take their clicks.
            await close_menus(page, self.settle_ms)
            raise

    async def _open_menu(self, page: Page, control: Locator) -> Locator:
        await control.click()
        # Read once it's open: Workday's buttons only point at their list while it shows.
        menu = await menu_for(page, control)
        try:
            await menu.wait_for(timeout=self.settle_ms)
        except PlaywrightError:
            # A click on the input doesn't always open react-select's menu; the arrow key does.
            await control.press("ArrowDown")
        return menu

    async def _walk(self, menu: Locator, option: str, fallbacks: Sequence[str] = ()) -> str:
        """Clicks the choice, and down "Job Boards > LinkedIn" one list at a time where a
        choice opens another, the way Workday's menus do. Returns the path it took: a saved
        step the tenant's list lacks is swapped for one of the fallbacks, if there are any."""
        steps = option.split(PATH)
        taken: list[str] = []
        above: list[str] = []
        for i, step in enumerate(steps):
            name = step
            if i:
                # Nasdaq's "LinkedIn > LinkedIn": the row above would be found again while its
                # list is still drawn.
                await self._new_list(menu, above)
            item = await scrolled_to(menu, name)
            # The list this step is in may not have replaced the one above it yet, and the old
            # one's rows can still be drawn meanwhile.
            loop = asyncio.get_running_loop()
            deadline = loop.time() + self.settle_ms / 1000
            while i and not await item.count() and loop.time() < deadline:
                await asyncio.sleep(0.25)
                item = await scrolled_to(menu, name)
            if i and not await item.count():
                choices = await all_choices(menu)
                if fallbacks and (swap := pick_option(choices, [name, *fallbacks])):
                    name = swap
                    item = await scrolled_to(menu, name)
                else:
                    raise FillError(
                        f"{name!r} isn't under {taken[-1]!r}: {', '.join(choices)}; "
                        f"save one as '{PATH.join(taken)}{PATH}<choice>'"
                    )
            opens_more = await item.locator(_MORE).count() > 0
            last = i == len(steps) - 1
            if opens_more:
                # Reading the list scrolls it back to the top, where a row further down isn't drawn.
                above = await all_choices(menu)
                item = await scrolled_to(menu, name)
            await item.click(timeout=self.settle_ms * 3)
            taken.append(name)
            if not opens_more:
                # A plain choice ends the path, as where "Job Boards" has no list of its own.
                return PATH.join(taken)
            if last:
                await menu.locator("[role=option]").first.wait_for(timeout=self.settle_ms)
                if fallbacks:
                    return await self._go_deeper(menu, taken, above, fallbacks)
                raise FillError(
                    f"{name!r} opens more choices: {', '.join(await self._new_list(menu, above))}; "
                    f"save one as '{PATH.join(taken)}{PATH}<choice>'"
                )
        return PATH.join(taken)

    async def _go_deeper(
        self, menu: Locator, taken: list[str], above: list[str], fallbacks: Sequence[str]
    ) -> str:
        """A path that ended on a choice with a list of its own. Under a company-site choice take
        the row naming that same site; else the fallback in it, or an "Other" row, which is
        honest under a tier the source rule picked."""
        for _ in range(3):
            choices = await self._new_list(menu, above)
            name = own_site_choice(taken[-1], choices) or pick_option(
                choices, [*fallbacks, "Other"]
            )
            if not name:
                message = (
                    f"{taken[-1]!r} opens more choices: {', '.join(choices)}; "
                    f"save one as '{PATH.join(taken)}{PATH}<choice>'"
                )
                if len(taken) == 1:
                    raise _DeadEnd(message, taken[0], above)
                raise FillError(message)
            item = await scrolled_to(menu, name)
            opens_more = await item.locator(_MORE).count() > 0
            await item.click(timeout=self.settle_ms * 3)
            taken.append(name)
            if not opens_more:
                return PATH.join(taken)
            above = choices
            await menu.locator("[role=option]").first.wait_for(timeout=self.settle_ms)
        raise FillError(
            f"{taken[-1]!r} opens more choices: {', '.join(await self._new_list(menu, above))}; "
            f"save one as '{PATH.join(taken)}{PATH}<choice>'"
        )

    async def _new_list(self, menu: Locator, above: list[str]) -> list[str]:
        """The choices of the list a click opened, once it has replaced the one above it."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.settle_ms / 1000
        choices = await all_choices(menu)
        # Midway through the swap the menu can read empty.
        while (choices == above or not choices) and loop.time() < deadline:
            await asyncio.sleep(0.25)
            choices = await all_choices(menu)
        return choices

    async def _search_and_pick(
        self,
        page: Page,
        field: FormField,
        value: str,
        current: str | list[str] | None,
        names: Sequence[str] = (),
        *,
        aliases: Sequence[str] = (),
    ) -> str:
        """A search-as-you-type dropdown, like a city lookup: type the start of the answer and
        take the suggestion that matches it. With names, only a row that is one of them. With
        aliases, and nothing found for the answer, each is searched in turn and a row is taken
        only if it is that very spelling."""
        # A menu whose choices couldn't be read for the one already chosen over it: what shows
        # there is the path's last step.
        value = value.rsplit(PATH, 1)[-1]
        search = value.split(",", maxsplit=1)[0].strip()

        spelled = [] if names else list(dict.fromkeys(aliases))

        def pick(texts: list[str]) -> str | None:
            return equal_option(texts, names) if names else _pick_place(texts, value, search)

        def shown(texts: list[str]) -> bool:
            return pick(texts) is not None or equal_option(texts, spelled) is not None

        if isinstance(current, str) and shown([current]):
            return current
        # Already chosen, as Workday sets a phone's country code to the address's country.
        chosen = current if isinstance(current, list) and len(current) == 1 else []
        if chosen and shown(chosen):
            return chosen[0]
        control = page.locator(field.key)
        missed: FillError | None = None
        texts: list[str] = []
        choice = None
        # A name is searched whole: its part before a comma can be another school's start.
        terms = list(dict.fromkeys([value, *names])) if names else [search]
        for turn, term in enumerate(terms):
            if turn:
                await self.pace()
            try:
                options = await self._suggestions(page, control, term)
            except FillError as exc:
                missed = missed or exc
                # Enter may have taken a lone match as it is: typing another name would add to
                # it or take it back off, so the pick is left to be judged.
                if self.search_on_enter:
                    break
                continue
            texts = await self._row_texts(options)
            choice = pick(texts)
            # Nor after "No Items.", when Enter may have taken the name all the same.
            if choice is not None or (
                self.search_on_enter and all(_NOTHING_FOUND.search(t) for t in texts)
            ):
                break
        if choice is None and missed is not None and not texts:
            # Only when the answer found nothing at all; Enter may have taken something already.
            found = None if self.search_on_enter else await self._alias_row(page, control, spelled)
            if found is None:
                raise missed
            options, texts, choice = found
        if choice is None:
            await close_menus(page, self.settle_ms)
            if names:
                await control.fill("")
                raise FillError(f"no row is named {' or '.join(map(repr, terms))}")
            # CVS's school search can say "No Items." and take the school on Enter all the same;
            # what the box shows afterwards is what decides.
            return value
        await options.nth(texts.index(choice)).click()
        # Workday's search lists stay open after a pick, over the questions below.
        await close_menus(page, self.settle_ms)
        return choice

    async def _alias_row(
        self, page: Page, control: Locator, aliases: Sequence[str]
    ) -> tuple[Locator, list[str], str] | None:
        """Searches each alias in turn for a row that is that alias word for word. Without
        one, the box is emptied of the last alias typed."""
        for alias in aliases:
            await self.pace()
            try:
                options = await self._suggestions(page, control, alias)
            except FillError:
                continue
            rows = await self._row_texts(options)
            if (row := equal_option(rows, [alias])) is not None:
                return options, rows, row
        if aliases:
            await close_menus(page, self.settle_ms)
            await control.fill("")
        return None

    async def _row_texts(self, options: Locator) -> list[str]:
        """What each row of a search's suggestions says, to match an answer against."""
        return [clean(t) for t in await options.all_inner_texts()]

    async def _suggestions(self, page: Page, control: Locator, term: str) -> Locator:
        await close_menus(page, self.settle_ms)
        await control.fill(term)
        if self.search_on_enter:
            await control.press("Enter")
        options = (await menu_for(page, control)).get_by_role("option")
        try:
            await options.first.wait_for(timeout=self.settle_ms)
        except PlaywrightError:
            # Typing alone doesn't always open react-select's menu; the arrow key does. Its
            # list is only pointed at once it's open, so the menu is looked up again.
            await control.press("ArrowDown")
            options = (await menu_for(page, control)).get_by_role("option")
            try:
                await options.first.wait_for(timeout=self.settle_ms)
            except PlaywrightError as exc:
                raise FillError(f"no suggestions for {term!r}") from exc
        return options

    async def _typed_pick(
        self,
        page: Page,
        field: FormField,
        names: Sequence[str],
        current: str | list[str] | None,
        missed: FillError,
        *,
        strict: bool = False,
    ) -> str:
        """A list that is searched as you type, where the rows read are only its first page: type
        each known name and take the row that is that name, never a near one."""

        def same(texts: list[str], name: str, *, searched: bool = False) -> str | None:
            if strict:
                return name if name in texts else None
            # Every row a search brought back is seen, so a campus's tagged twin would be too.
            return (school_option if searched else equal_option)(texts, [name])

        if isinstance(current, str) and any(same([current], name) for name in names):
            return current
        control = page.locator(field.key)
        # A button or a [role=combobox] div opens a fixed list: nothing to type into.
        if not await control.evaluate("el => el.tagName === 'INPUT' && !el.readOnly"):
            raise missed
        await close_menus(page, self.settle_ms)
        try:
            for name in names:
                await self.pace()
                await control.click()
                await control.fill("")
                await control.press_sequentially(name, delay=120)
                menu = await self._settled_menu(page, control)
                texts = [clean(t) for t in await menu.get_by_role("option").all_inner_texts()]
                if (hit := same(texts, name, searched=True)) is not None:
                    # By name: the list may have been redrawn since it was read.
                    await (await scrolled_to(menu, hit)).click()
                    await close_menus(page, self.settle_ms)
                    return hit
            await control.fill("")
        except PlaywrightError:
            await close_menus(page, self.settle_ms)
            raise missed from None
        await close_menus(page, self.settle_ms)
        raise missed

    async def _settled_menu(self, page: Page, control: Locator) -> Locator:
        """The menu once a typed search has been answered: past the page's own wait
        before it asks, with nothing still loading and the count no longer changing."""
        loop = asyncio.get_running_loop()
        start = loop.time()
        # Typing alone doesn't always open react-select's menu; the arrow key does.
        menu = await menu_for(page, control)
        if not await menu.count():
            await control.press("ArrowDown")
            menu = await menu_for(page, control)
        rows = menu.get_by_role("option")
        count = -1
        while True:
            await asyncio.sleep(0.25)
            now = await rows.count()
            loading = await menu.locator(_LOADING).count()
            waited = loop.time() - start
            if waited >= self.settle_ms / 1000 and not loading and now == count:
                return menu
            if waited >= self.settle_ms * 3 / 1000:
                return menu
            count = now

    async def _type_ahead(
        self,
        page: Page,
        field: FormField,
        value: str | list[str],
        current: str | list[str] | None,
        names: Sequence[str] = (),
        *,
        aliases: Sequence[str] = (),
    ) -> str | list[str]:
        if isinstance(value, list) and len(value) > 1:
            return await self._pick_each(page, field, value, current)
        return await self._search_and_pick(
            page, field, first_choice(value), current, names, aliases=aliases
        )

    async def _pick_each(
        self, page: Page, field: FormField, values: list[str], current: str | list[str] | None
    ) -> list[str]:
        """Several answers for one search box, like Workday's skills: each looked up and taken
        only where a suggestion is the very same thing. The rest are left out, not guessed."""
        picked = [clean(c) for c in (current if isinstance(current, list) else [])]
        control = page.locator(field.key)
        for value in values:
            if norm(value) in {norm(p) for p in picked}:
                continue
            # The list follows each new search; Workday's sits in the box and won't close here.
            await control.fill(value)
            if self.search_on_enter:
                await control.press("Enter")
            menu = await menu_for(page, control)
            options = menu.get_by_role("option")
            try:
                # Workday says "No Items." for a skill its list doesn't have.
                found = options.or_(menu.get_by_text(_NOTHING_FOUND))
                await found.first.wait_for(timeout=min(self.settle_ms, _SEARCH_MS))
            except PlaywrightError:
                continue
            texts = [clean(t) for t in await options.all_inner_texts()]
            same = next((i for i, t in enumerate(texts) if norm(t) == norm(value)), None)
            if same is not None:
                # Workday ticks a search's only find on Enter, and a click would untick it.
                if not _ticked(await options.nth(same).get_attribute("aria-label")):
                    await options.nth(same).click()
                picked.append(texts[same])
            await self.pace()
        await control.fill("")
        # Its list closes once the box loses focus.
        await control.blur()
        await close_menus(page, self.settle_ms)
        return picked


# How long a search box gets to suggest something for each of several answers.
_SEARCH_MS = 2500


def check_only_among(rows: Sequence[str], allowed: Sequence[str]) -> None:
    """Stops unless a menu's rows are exactly `allowed`, so an answer meant only for a plain
    pick is never matched to a longer row like "Yes, including marketing"."""
    named = " and ".join(allowed)
    if not rows:
        raise FillError(f"its rows couldn't be read to check it offers only {named}")
    if len(rows) != len(allowed) or not all(equal_option(rows, [n]) for n in allowed):
        raise FillError(f"this menu offers something other than just {named}: answer it here")


def check_sole_row(rows: Sequence[str], allowed: Sequence[str]) -> str:
    """The one row a menu may offer, which is then picked word for word: stops if it has none
    read, any other row, or a row that isn't one of `allowed`."""
    real = [r for r in rows if not is_placeholder(r)]
    if not real:
        raise FillError("its rows couldn't be read to check it offers just one to accept")
    if len(real) != 1 or norm(real[0]) not in {norm(a) for a in allowed}:
        raise FillError("this menu doesn't offer just one row to accept: answer it here")
    return real[0]


def _ticked(label: str | None) -> bool:
    """Workday labels its list rows "GO checked" or "GO not checked"."""
    text = norm(label or "")
    return text.endswith(" checked") and not text.endswith(" not checked")


def _wanted(value: str | list[str] | FileRef) -> str | list[str]:
    return value.path.name if isinstance(value, FileRef) else value


def _with_dial_code(field: FormField, text: str, current: str | list[str] | None) -> str:
    """A phone box that starts at the country's code ("+1") reads whatever follows as the rest
    of an international number, so the code stays in front."""
    if (
        field.kind == "tel"
        and isinstance(current, str)
        and _DIAL_CODE.fullmatch(current)
        and not text.lstrip().startswith("+")
    ):
        return f"{current} {text}"
    return text


async def _confirmation(page: Page) -> str | None:
    return matching_lines(await page.locator("body").inner_text(), CONFIRMATION)
