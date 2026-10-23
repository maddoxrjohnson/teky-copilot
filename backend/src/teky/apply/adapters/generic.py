import asyncio
import contextlib
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import ClassVar
from urllib.parse import urlsplit

import structlog
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Locator, Page

from teky.apply.adapters.base import (
    CAPTCHA_AFTER_SUBMIT,
    CODE_REQUESTED,
    POSTING_CLOSED,
    WORKDAY_ACCOUNT,
    EmailCheck,
    FieldFill,
    FillReport,
    Pace,
    SubmitResult,
)
from teky.apply.answers import PATH
from teky.apply.browser import pause, untraced
from teky.apply.escalation import CONFIRMATION, PageSignals, read_signals
from teky.apply.form import OPEN_MENU, SUBMITS_JS, FormField, clean, close_menus, extract_fields
from teky.apply.sheet import Answer, Documents, FileRef, norm, pick_option

log = structlog.get_logger()

TEXT_KINDS = frozenset({"text", "textarea", "email", "tel", "url", "date"})
_YES = frozenset({"yes", "true", "y", "i agree", "agree", "checked"})
_SUBMIT_MARK = "data-teky-submit"


class FillError(Exception):
    pass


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

# Marks the lone "Apply" control that opens the form, if it can't be the one that sends it: a
# real link, or a button outside any form on a page with nothing to fill in yet. An "Apply"
# button on a form is usually that form's submit.
_FIND_APPLY_JS = """([mark, words]) => {
  const shown = (el) => el.checkVisibility({ visibilityProperty: true }) && !el.disabled;
  const pattern = new RegExp(words, "i");
  const text = (el) => (el.innerText || el.getAttribute("aria-label") || "").trim();
  document.querySelectorAll(`[${mark}]`).forEach((el) => el.removeAttribute(mark));
  const found = [...document.querySelectorAll("a[href], button, [role=button], [role=link]")]
    .filter((el) => shown(el) && pattern.test(text(el)));
  if (found.length !== 1) return false;
  const [el] = found;
  const link = el.tagName === "A" && !/^\\s*(javascript:|#)/i.test(el.getAttribute("href"));
  const fillable = [...document.querySelectorAll(
    "input:not([type=hidden], [type=submit], [type=button], [type=reset], [type=image]), " +
      "select, textarea, [role=combobox], [contenteditable=true]"
  )].some(shown);
  if (!link && (fillable || el.closest("form") || el.form)) return false;
  el.setAttribute(mark, "");
  return true;
}"""
# Workday's own sign-in controls, rather than its data-automation-id attributes in general,
# which other sites use as test hooks too.
_WORKDAY_SIGN_IN = (
    "[data-automation-id=signInContent], [data-automation-id=signInLink], "
    "[data-automation-id=utilityButtonSignIn], [data-automation-id=createAccountLink]"
)
# What boards show in place of the form once a posting is taken down or filled: a short line
# of its own, not a sentence in a description like "not accepting applications from agencies".
CLOSED_POSTING = re.compile(
    r"^[^\n]{0,60}\b(?:"
    r"(?:no longer|not) accepting applications(?! (?:from|by|via|through))"
    r"|(?:job|position|posting) (?:you requested was )?not found"
    r"|(?:job|position|posting) (?:is )?no longer (?:available|open|active)"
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
_FILLABLE = (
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

    @classmethod
    def matches(cls, url: str) -> bool:
        return True

    def application_url(self, url: str) -> str:
        return url

    async def open(self, page: Page, url: str) -> None:
        await self._goto(page, self.application_url(url))
        if self.form_selector:
            await page.locator(self.form_selector).first.wait_for(state="attached")
            return
        await page.wait_for_load_state("load")
        await self._drawn(page)
        if await page.locator("form input:visible, form textarea:visible").count():
            return
        await self._follow_apply(page)

    async def _drawn(self, page: Page) -> None:
        """Waits for the page to show something to act on: a form, the posting closed, a
        login, or an Apply control. Many careers pages only draw these from script."""
        shown = (
            page.locator(_FORM_CONTROLS)
            .or_(page.locator("input[type=password]:visible"))
            .or_(page.get_by_text(CLOSED_POSTING))
            .or_(page.get_by_role("link", name=re.compile(_APPLY_WORDS, re.IGNORECASE)))
            .or_(page.get_by_role("button", name=re.compile(_APPLY_WORDS, re.IGNORECASE)))
            .or_(page.locator(_WORKDAY_SIGN_IN))
        )
        with contextlib.suppress(PlaywrightError):
            await shown.first.wait_for(timeout=self.form_timeout_ms)

    async def _goto(self, page: Page, url: str) -> None:
        # The URL came from an email or a scraped page; file: or javascript: must never load.
        if urlsplit(url).scheme not in ("http", "https"):
            raise ValueError(f"refusing to open {url!r}: not an http(s) URL")
        await page.goto(url, wait_until="domcontentloaded")

    async def _follow_apply(self, page: Page) -> None:
        """A careers page that hides the form behind a single "Apply" link or button. Opening
        must never send anything, so a control that might be a submit is left alone."""
        if await page.evaluate(_FIND_APPLY_JS, [_APPLY_MARK, _APPLY_WORDS]):
            await page.locator(f"[{_APPLY_MARK}]").click()
            await page.wait_for_load_state("load")
            await self._drawn(page)

    async def fields(self, page: Page) -> list[FormField]:
        return await extract_fields(page)

    async def detect_blockers(self, page: Page) -> list[str]:
        signals = await read_signals(page)
        blockers = await self._common_blockers(page, signals)
        if await page.locator(_WORKDAY_SIGN_IN).count():
            blockers.append(WORKDAY_ACCOUNT)
        elif signals.login_wall:
            blockers.append("the form wants a login or a new account")
        return blockers

    async def _common_blockers(self, page: Page, signals: PageSignals) -> list[str]:
        """What stops any site's form: a CAPTCHA to solve, or the posting closed."""
        blockers = [f"{signals.captcha} challenge"] if signals.captcha else []
        if await self._closed(page):
            blockers.append(POSTING_CLOSED)
        return blockers

    async def _closed(self, page: Page) -> bool:
        # A form still on the page means the wording is about some other posting.
        if await page.locator(_FILLABLE).count():
            return False
        return bool(CLOSED_POSTING.search(await page.locator("body").inner_text()))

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
            if error is None and not _same(field, expected, actual):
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
            return current[0] if isinstance(current, list) and len(current) == 1 else current
        return current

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
            text = value if isinstance(value, str) else ", ".join(value)
            control = page.locator(field.key)
            if await control.input_value() != text:
                await control.fill(text)
            return text
        if field.kind == "checkbox":
            return await self._check(page, field, value, current, exact=exact)
        several = isinstance(value, list) and len(value) > 1
        if field.kind == "combobox" and (not field.options or several):
            return await self._type_ahead(page, field, value, current)

        option = _option(field, _first(value), exact=exact, partial=self.partial_lists)
        if current == option:
            return option
        if field.kind == "select":
            await page.locator(field.key).select_option(label=option)
        elif field.kind == "radio":
            await self._choose(page, field, option)
        else:
            await self._pick(page, page.locator(field.key), option)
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
            wanted = [_option(field, v, exact=exact) for v in values]
        if sorted(current or []) == sorted(wanted):
            return wanted
        for option in field.options:
            await (await _option_control(page, field, option)).set_checked(option in wanted)
        return wanted

    async def _choose(self, page: Page, field: FormField, option: str) -> None:
        control = await _option_control(page, field, option)
        if await control.evaluate(SUBMITS_JS):
            raise FillError("its buttons would send the form, so it's left to a person")
        if await control.evaluate("el => el.tagName") == "INPUT":
            await control.check()
        else:
            # A row of buttons standing in for radios, the way Ashby draws Yes/No.
            await control.click()

    async def _pick(self, page: Page, control: Locator, option: str) -> None:
        if await control.evaluate(SUBMITS_JS):
            raise FillError("opening it would send the form, so it's left to a person")
        await control.click()
        # Read once it's open: Workday's buttons only point at their list while it shows.
        menu = await _menu_for(page, control)
        try:
            await menu.wait_for(timeout=self.settle_ms)
        except PlaywrightError:
            # A click on the input doesn't always open react-select's menu; the arrow key does.
            await control.press("ArrowDown")
        try:
            await self._walk(menu, option)
        except (PlaywrightError, FillError):
            # Left open, the menu would sit over the next fields and take their clicks.
            await close_menus(page, self.settle_ms)
            raise

    async def _walk(self, menu: Locator, option: str) -> None:
        """Clicks the choice, and down "Job Boards > LinkedIn" one list at a time where a
        choice opens another, the way Workday's menus do."""
        steps = option.split(PATH)
        for i, step in enumerate(steps):
            item = await _scrolled_to(menu, step)
            opens_more = await item.locator(_MORE).count() > 0
            await item.click(timeout=self.settle_ms * 3)
            if not opens_more:
                # A plain choice ends the path, as where "Job Boards" has no list of its own.
                return
            if i == len(steps) - 1:
                await menu.locator("[role=option]").first.wait_for(timeout=self.settle_ms)
                raise FillError(
                    f"{step!r} opens more choices: {', '.join(await _all_choices(menu))}; "
                    f"save one as '{option}{PATH}<choice>'"
                )

    async def _search_and_pick(
        self, page: Page, field: FormField, value: str, current: str | list[str] | None
    ) -> str:
        """A search-as-you-type dropdown, like a city lookup: type the start of the answer and
        take the suggestion that matches it."""
        # A menu whose choices couldn't be read for the one already chosen over it: what shows
        # there is the path's last step.
        value = value.rsplit(PATH, 1)[-1]
        search = value.split(",", maxsplit=1)[0].strip()
        if isinstance(current, str) and pick_option([current], [value, search]):
            return current
        # Already chosen, as Workday sets a phone's country code to the address's country.
        chosen = current if isinstance(current, list) and len(current) == 1 else []
        if chosen and pick_option(chosen, [value, search]):
            return chosen[0]
        control = page.locator(field.key)
        await close_menus(page, self.settle_ms)
        await control.fill(search)
        if self.search_on_enter:
            await control.press("Enter")
        options = (await _menu_for(page, control)).get_by_role("option")
        try:
            await options.first.wait_for(timeout=self.settle_ms)
        except PlaywrightError as exc:
            raise FillError(f"no suggestions for {search!r}") from exc
        texts = [clean(t) for t in await options.all_inner_texts()]
        choice = pick_option(texts, [value, search])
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
        return await self._search_and_pick(page, field, _first(value), current)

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
            menu = await _menu_for(page, control)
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


_NOTHING_FOUND = re.compile(r"^\s*no (items|results|matches)", re.IGNORECASE)
# How long a search box gets to suggest something for each of several answers.
_SEARCH_MS = 2500


async def _menu_for(page: Page, control: Locator) -> Locator:
    owned = await control.get_attribute("aria-controls") or await control.get_attribute("aria-owns")
    if owned:
        return page.locator(f"[id={json.dumps(owned)}]")
    return _open_menu(page)


def _open_menu(page: Page) -> Locator:
    # Not every combobox points at its menu with aria-controls; the open menu is the one shown,
    # and a popup opened last sits last on the page.
    return page.locator(OPEN_MENU).last


def _first(value: str | list[str]) -> str:
    if isinstance(value, str):
        return value
    if len(value) != 1:
        raise FillError(f"expected one choice, got {value}")
    return value[0]


# A menu choice that opens another list instead of being chosen, as Workday draws it.
_MORE = '.wd-icon-chevron-right-small, [data-uxi-multiselectlistitem-hassidecharm="true"]'


# Scrolls a list on by most of its height; false once it's at the end.
_SCROLL_JS = """(el, top) => {
  const box = [el, ...el.querySelectorAll("*")].find(
    (n) => n.scrollHeight > n.clientHeight + 4 && getComputedStyle(n).overflowY !== "visible");
  if (!box) return false;
  const before = box.scrollTop;
  box.scrollTop = top ? 0 : before + Math.max(box.clientHeight * 0.8, 20);
  return box.scrollTop !== before;
}"""
# Workday draws only the rows of a long list that are in view.
_MAX_SCROLLS = 60


async def _scrolled_to(menu: Locator, name: str) -> Locator:
    item = _choice_in(menu, name)
    for _ in range(_MAX_SCROLLS):
        if await item.count():
            break
        if not await menu.evaluate(_SCROLL_JS, False):
            break
        await asyncio.sleep(0.1)
    return item


async def _all_choices(menu: Locator) -> list[str]:
    seen: dict[str, None] = {}
    await menu.evaluate(_SCROLL_JS, True)
    for _ in range(_MAX_SCROLLS):
        await asyncio.sleep(0.1)
        for text in await menu.locator("[role=option]").all_inner_texts():
            seen.setdefault(clean(text), None)
        if not await menu.evaluate(_SCROLL_JS, False):
            break
    return [t for t in seen if t]


def _choice_in(menu: Locator, name: str) -> Locator:
    # Workday names its menu items "Job Boards not checked"; the label alone is the choice.
    labelled = menu.locator(f"[role=option]:has([data-automation-label={json.dumps(name)}])")
    return labelled.or_(menu.get_by_role("option", name=name, exact=True)).first


async def _option_control(page: Page, field: FormField, option: str) -> Locator:
    index = field.options.index(option)
    if field.option_keys:
        keyed = page.locator(field.option_keys[index])
        # Workday redraws a group under new ids; it keeps the order, so its place still holds.
        if await keyed.count():
            return keyed
    return page.locator(field.key).nth(index)


def _option(field: FormField, value: str, *, exact: bool = False, partial: bool = False) -> str:
    if value in field.options:
        return value
    if PATH in value:
        # "Job Boards > LinkedIn": only the first step is among the options read off the page.
        first, rest = value.split(PATH, 1)
        return f"{_option(field, first, exact=exact)}{PATH}{rest}"
    option = None if exact else pick_option(field.options, [value])
    if option is not None:
        return option
    if partial and field.kind == "combobox":
        # A long list draws only the rows in view, so what was read of it isn't all it holds:
        # the pick scrolls it for the rest.
        return value
    if exact:
        raise FillError("the reviewed answer isn't among the options any more")
    raise FillError(f"{value!r} isn't one of {field.options}")


def _wanted(value: str | list[str] | FileRef) -> str | list[str]:
    return value.path.name if isinstance(value, FileRef) else value


def _same(field: FormField, expected: str | list[str], actual: str | list[str] | None) -> bool:
    if field.kind == "checkbox":
        return sorted(expected) == sorted(actual or [])
    if field.kind in TEXT_KINDS:
        return expected == actual
    if isinstance(expected, list) and isinstance(actual, list):
        # A search box taking several: what was picked has to be among what it shows.
        return {clean(e) for e in expected} <= {clean(a) for a in actual}
    if isinstance(expected, str) and PATH in expected:
        # The menu shows only the step it stopped at once it's chosen.
        shown = actual[0] if isinstance(actual, list) and len(actual) == 1 else actual
        return isinstance(shown, str) and clean(shown) in expected.split(PATH)
    if isinstance(actual, list) and isinstance(expected, str):
        # A multi-select dropdown answered with one choice reads back as a list of it.
        return [clean(a) for a in actual] == [expected]
    return isinstance(actual, str) and isinstance(expected, str) and clean(actual) == expected


async def _confirmation(page: Page) -> str | None:
    text = await page.locator("body").inner_text()
    lines = [line.strip() for line in text.splitlines() if CONFIRMATION.search(line)]
    return " ".join(lines)[:500] or None
