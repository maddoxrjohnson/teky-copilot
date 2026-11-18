import asyncio
import contextlib
import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import ClassVar
from urllib.parse import urlsplit

import structlog
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Locator, Page

from teky.apply.adapters import workday_account
from teky.apply.adapters.base import (
    CAPTCHA_AFTER_SUBMIT,
    CODE_REQUESTED,
    GONE,
    POSTING_CLOSED,
    SERVER_ERROR,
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
from teky.apply.answers.source import COMPANY_SITE, FALLBACK_SOURCES, asks_source
from teky.apply.browser import pause, untraced
from teky.apply.escalation import CONFIRMATION, PageSignals, read_signals
from teky.apply.form import (
    SITE_WIDGET_JS,
    SUBMITS_JS,
    FormField,
    clean,
    close_menus,
    extract_fields,
)
from teky.apply.sheet import PATH, Answer, Documents, FileRef, norm, pick_option

log = structlog.get_logger()

_YES = frozenset({"yes", "true", "y", "i agree", "agree", "checked"})
_SUBMIT_MARK = "data-teky-submit"
_NOTHING_FOUND = re.compile(r"^\s*no (items|results|matches)", re.IGNORECASE)
# A menu choice that opens another list instead of being chosen, as Workday draws it.
_MORE = '.wd-icon-chevron-right-small, [data-uxi-multiselectlistitem-hassidecharm="true"]'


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
# What boards show in place of the form once a posting is taken down or filled: a short line
# of its own, not a sentence in a description like "not accepting applications from agencies".
CLOSED_POSTING = re.compile(
    r"^[^\n]{0,60}\b(?:"
    r"(?:no longer|not) accepting applications(?! (?:from|by|via|through))"
    r"|(?:job|position|posting) (?:you requested was )?not found"
    r"|(?:job|position|posting) (?:is )?no longer (?:available|open|active)"
    r"|(?:job|position|posting) you(?:['\u2019]re| are) looking for is no longer"
    r" (?:available|open|active)"
    r"|(?:job|position) has (?:already )?been filled"
    r"|(?:job|position|posting) (?:has been|is) closed"
    r")\b[^\n]{0,40}$",
    re.IGNORECASE | re.MULTILINE,
)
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
    # How many rows a paged dropdown loads at once: a list that came back this full has more
    # behind it, which only typing the answer reaches.
    page_rows: ClassVar[int | None] = None

    name: ClassVar[str] = "generic"
    # The application form, waited for after opening the page.
    form_selector: ClassVar[str | None] = None
    submit_selector: ClassVar[str | None] = None
    steps: ClassVar[bool] = False
    # Whether a type-ahead box only searches once Enter is pressed.
    search_on_enter: ClassVar[bool] = False
    # How long a page drawn by its scripts gets to show its form after it has loaded.
    form_timeout_ms: ClassVar[float] = 10_000

    @classmethod
    def matches(cls, url: str) -> bool:
        return True

    def application_url(self, url: str) -> str:
        return url

    async def open(self, page: Page, url: str) -> None:
        await self._goto(page, self.application_url(url))
        if self.form_selector:
            # An error page never grows the form; detect_blockers reports why.
            if not await self._answered_error(page):
                await page.locator(self.form_selector).first.wait_for(state="attached")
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

    async def _goto(self, page: Page, url: str) -> None:
        # The URL came from an email or a scraped page; file: or javascript: must never load.
        if urlsplit(url).scheme not in ("http", "https"):
            raise ValueError(f"refusing to open {url!r}: not an http(s) URL")
        await page.goto(url, wait_until="domcontentloaded")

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
        elif signals.login_wall:
            blockers.append("the form wants a login or a new account")
        return blockers

    async def _common_blockers(self, page: Page, signals: PageSignals) -> list[str]:
        """What stops any site's form: a CAPTCHA to solve, or the posting closed."""
        blockers = [f"{signals.captcha} challenge"] if signals.captcha else []
        if await self._closed(page):
            blockers.append(POSTING_CLOSED)
        elif (
            not signals.captcha
            and (code := await status(page)) >= 500
            and not await self._form_shown(page)
        ):
            blockers.append(SERVER_ERROR.format(status=code))
        return blockers

    async def _closed(self, page: Page) -> bool:
        # A form still on the page means the wording is about some other posting.
        if await self._form_shown(page):
            return False
        if await status(page) in GONE:
            return True
        return bool(CLOSED_POSTING.search(await page.locator("body").inner_text()))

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
        await button.click()
        return await self._outcome(page, after_code=after_code)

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

    async def add_entries(self, page: Page, wanted: Mapping[str, int]) -> list[str]:
        return []

    async def email_check(self, page: Page) -> EmailCheck | None:
        return None

    async def verify_email(self, page: Page, proof: str) -> None:
        raise FillError("this site has no email to confirm")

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

    async def _outcome(self, page: Page, *, after_code: bool = False) -> SubmitResult:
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
                return SubmitResult(confirmed=False, url=page.url, blocker=blocker)
            await asyncio.sleep(0.25)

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
            if await control.input_value() != text:
                await control.fill(text)
            return text
        if field.kind == "checkbox":
            return await self._check(page, field, value, current, exact=exact)
        several = isinstance(value, list) and len(value) > 1
        if field.kind == "combobox" and (
            not field.options
            or several
            or (
                self._one_page_of_more(field)
                and not _on_the_list(field, first_choice(value), exact=exact)
            )
        ):
            return await self._type_ahead(page, field, value, current)

        option = option_for(field, first_choice(value), exact=exact, partial=self.partial_lists)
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
        await control.click()
        # Read once it's open: Workday's buttons only point at their list while it shows.
        menu = await menu_for(page, control)
        try:
            await menu.wait_for(timeout=self.settle_ms)
        except PlaywrightError:
            # A click on the input doesn't always open react-select's menu; the arrow key does.
            await control.press("ArrowDown")
        try:
            return await self._walk(menu, option, fallbacks)
        except (PlaywrightError, FillError):
            # Left open, the menu would sit over the next fields and take their clicks.
            await close_menus(page, self.settle_ms)
            raise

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
        """A path that ended on a choice with a list of its own: take the fallback in it, or an
        "Other" row, which is honest under a tier the source rule picked. Under the company-site
        tier a lone row is taken too: it only names the same careers site."""
        for _ in range(3):
            choices = await self._new_list(menu, above)
            name = pick_option(choices, [*fallbacks, "Other"])
            if not name and len(choices) == 1 and pick_option([taken[-1]], COMPANY_SITE):
                name = choices[0]
            if not name:
                raise FillError(
                    f"{taken[-1]!r} opens more choices: {', '.join(choices)}; "
                    f"save one as '{PATH.join(taken)}{PATH}<choice>'"
                )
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

    def _one_page_of_more(self, field: FormField) -> bool:
        return (
            field.kind == "combobox"
            and self.page_rows is not None
            and len(field.options) >= self.page_rows
        )

    async def _search(self, page: Page, field: FormField, search: str) -> Locator:
        """Types into a search box and returns the suggestions it lists."""
        control = page.locator(field.key)
        await close_menus(page, self.settle_ms)
        await control.fill(search)
        if self.search_on_enter:
            await control.press("Enter")
        options = (await menu_for(page, control)).get_by_role("option")
        try:
            await options.first.wait_for(timeout=self.settle_ms)
        except PlaywrightError:
            # Typing alone doesn't always open react-select's menu; the arrow key does. Its list
            # is only pointed at once it's open, so the menu is looked up again.
            await control.press("ArrowDown")
            options = (await menu_for(page, control)).get_by_role("option")
            try:
                await options.first.wait_for(timeout=self.settle_ms)
            except PlaywrightError as exc:
                raise FillError(f"no suggestions for {search!r}") from exc
        return options

    async def _search_exact(
        self, page: Page, field: FormField, value: str, current: str | list[str] | None
    ) -> str:
        """Takes the suggestion that is the very same thing as the answer. A school past the
        first page has near-namesakes (a branch campus), so nothing looser is taken."""
        if isinstance(current, str) and norm(current) == norm(value):
            return current
        try:
            options = await self._search(page, field, value)
        except FillError:
            # Nothing listed leaves the menu open with the answer typed in the box.
            await page.locator(field.key).fill("")
            await close_menus(page, self.settle_ms)
            raise
        texts = [clean(t) for t in await options.all_inner_texts()]
        same = next((i for i, t in enumerate(texts) if norm(t) == norm(value)), None)
        if same is None:
            await close_menus(page, self.settle_ms)
            raise FillError(f"{value!r} isn't among the suggestions for it")
        await options.nth(same).click()
        await close_menus(page, self.settle_ms)
        return texts[same]

    async def _search_and_pick(
        self, page: Page, field: FormField, value: str, current: str | list[str] | None
    ) -> str:
        """A search-as-you-type dropdown, like a city lookup: type the start of the answer and
        take the suggestion that matches it."""
        # A menu whose choices couldn't be read for the one already chosen over it: what shows
        # there is the path's last step.
        value = value.rsplit(PATH, 1)[-1]
        search = value.split(",", maxsplit=1)[0].strip()
        if isinstance(current, str) and _pick_place([current], value, search):
            return current
        # Already chosen, as Workday sets a phone's country code to the address's country.
        chosen = current if isinstance(current, list) and len(current) == 1 else []
        if chosen and _pick_place(chosen, value, search):
            return chosen[0]
        options = await self._search(page, field, search)
        texts = [clean(t) for t in await options.all_inner_texts()]
        choice = _pick_place(texts, value, search)
        if choice is None:
            # CVS's school search can say "No Items." and take the school on Enter all the same;
            # what the box shows afterwards is what decides.
            await close_menus(page, self.settle_ms)
            return value
        await options.nth(texts.index(choice)).click()
        # Workday's search lists stay open after a pick, over the questions below.
        await close_menus(page, self.settle_ms)
        return choice

    async def _type_ahead(
        self, page: Page, field: FormField, value: str | list[str], current: str | list[str] | None
    ) -> str | list[str]:
        if isinstance(value, list) and len(value) > 1:
            return await self._pick_each(page, field, value, current)
        if field.options:
            # Only reached for a list that came back one full page: its rows are no proof the
            # answer isn't there.
            return await self._search_exact(page, field, first_choice(value), current)
        return await self._search_and_pick(page, field, first_choice(value), current)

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


def _on_the_list(field: FormField, value: str, *, exact: bool) -> bool:
    try:
        option_for(field, value, exact=exact)
    except FillError:
        return False
    return True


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
