import asyncio
import contextlib
import re
from functools import cache
from pathlib import Path
from typing import Any, Literal

from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Locator, Page
from pydantic import Field

from teky.apply.profile import Schema
from teky.resume.verify import squash_spaces

FieldKind = Literal[
    "text",
    "textarea",
    "email",
    "tel",
    "url",
    "select",
    "radio",
    "checkbox",
    "file",
    "date",
    "combobox",
]
CHOICE_KINDS = frozenset({"select", "radio", "checkbox", "combobox"})
TEXT_KINDS = frozenset({"text", "textarea", "email", "tel", "url", "date"})

REQUIRED_MARK = re.compile(r"\s*(?:[*✱]+|\(required\))\s*$", re.IGNORECASE)
# A closing star that ends an emphasised word ("*preferred*") isn't a required mark.
_EMPHASISED_END = re.compile(r"(?<!\S)\*([^*\s][^*]*?)\*\s*$")
# Only these become an aside; other emphasised words keep counting toward what is asked.
_EMPHASISED_QUALIFIERS = frozenset(
    {"preferred", "optional", "if any", "if applicable", "required", "not required"}
)
_SCRIPT = Path(__file__).with_name("extract_fields.js")
# Clicking one of these sends the form it belongs to.
SUBMITS_JS = "el => el.tagName === 'BUTTON' && el.type === 'submit' && !!el.form"


def _unemphasise(match: re.Match[str]) -> str:
    words = match[1]
    after_text = bool(match.string[: match.start()].strip())
    return f"({words})" if after_text and words.lower() in _EMPHASISED_QUALIFIERS else words


def strip_required_mark(label: str) -> tuple[str, bool]:
    """The label without a trailing required mark, and whether it had one."""
    label = _EMPHASISED_END.sub(_unemphasise, label)
    if REQUIRED_MARK.search(label):
        return REQUIRED_MARK.sub("", label), True
    return label, False


class FormField(Schema):
    # A CSS selector that finds the control (or the group's inputs) again on the same page.
    key: str
    label: str
    kind: FieldKind
    required: bool = False
    options: list[str] = Field(default_factory=list)
    # For a group of boxes or buttons, the selector of the one that picks each option. Only
    # good on the page it was read from, so it's never stored or sent out.
    option_keys: list[str] = Field(default_factory=list, exclude=True)
    current_value: str | list[str] | None = None
    section: str | None = None
    help_text: str | None = None
    # The box's maxlength: the browser silently cuts anything longer.
    max_length: int | None = Field(default=None, ge=1)
    # What an earlier prepare read of a menu that a pick it made now covers, kept to check that
    # pick against on the next one. Never offered as options: the page didn't show them.
    menu_before: list[str] = Field(default_factory=list)

    @property
    def is_choice(self) -> bool:
        # A combobox with nothing to pick from is a type-ahead search, so it gets typed into.
        return self.kind in CHOICE_KINDS and bool(self.options)


PAGE_CHROME_JS = _SCRIPT.with_name("page_chrome.js").read_text(encoding="utf-8")
SITE_WIDGET_JS = (
    _SCRIPT.with_name("site_widget.js")
    .read_text(encoding="utf-8")
    .replace("__PAGE_CHROME__", PAGE_CHROME_JS)
)


@cache
def _script() -> str:
    # The extractor reads `siteWidget` from the scope this wrapper gives it.
    return f"((siteWidget) => ({_SCRIPT.read_text(encoding='utf-8')})())({SITE_WIDGET_JS})"


def clean(text: Any) -> str:
    return squash_spaces(str(text or ""))


def _help(text: Any) -> str | None:
    # react-select points aria-describedby at its "Select..." placeholder.
    text = clean(text)
    return None if not text or re.fullmatch(r"select\W*", text, re.IGNORECASE) else text


def normalize_fields(raw: list[dict[str, Any]]) -> list[FormField]:
    fields: list[FormField] = []
    seen: set[str] = set()
    for item in raw:
        key = item["key"]
        if key in seen:
            continue
        seen.add(key)
        label = clean(item.get("label"))
        required = bool(item.get("required"))
        label, marked = strip_required_mark(label)
        required = required or marked
        # Blank and repeated labels are dropped, and each option kept holds on to its selector.
        labels = [clean(o) for o in item.get("options") or []]
        selectors = item.get("option_keys") or [""] * len(labels)
        picks: dict[str, str] = {}
        for option, selector in zip(labels, selectors, strict=True):
            if option:
                picks.setdefault(option, selector)
        options = list(picks)
        option_keys = [k for k in picks.values() if k]
        value = item.get("current_value")
        if isinstance(value, list):
            value = [clean(v) for v in value if clean(v)]
        elif value is not None:
            value = clean(value) or None
        fields.append(
            FormField(
                key=key,
                label=label or key,
                kind=item["kind"],
                required=required,
                options=options,
                option_keys=option_keys,
                current_value=value,
                section=clean(item.get("section")) or None,
                help_text=_help(item.get("help_text")),
                max_length=item.get("max_length"),
            )
        )
    return fields


# An open dropdown's list. Workday shows a picker's chosen items as a listbox too, lying
# flat beside its search box, and that one never closes.
OPEN_MENU = (
    "[role=listbox]:not([data-automation-id=selectedItemList]):not([aria-orientation=horizontal])"
    ":visible"
)


# Workday's picker hides its search box under the item already chosen; a click can't reach
# it, so there's nothing to open.
_COVERED_JS = """el => {
  el.scrollIntoView({ block: "center" });
  const box = el.getBoundingClientRect();
  const hit = document.elementFromPoint(box.left + box.width / 2, box.top + box.height / 2);
  return !!hit && !el.contains(hit) && !hit.contains(el) && !hit.closest("label");
}"""


async def probe_options(page: Page, key: str, timeout_ms: float) -> list[str]:
    """Open a react-select style dropdown, which only renders its options while open."""
    control = page.locator(key)
    # Phone widgets keep a hidden country listbox on the page, so only a shown one counts.
    shown = page.locator(f"{OPEN_MENU} [role=option]").first
    try:
        if await control.evaluate(SUBMITS_JS) or await control.evaluate(_COVERED_JS):
            return []
        await control.click(timeout=timeout_ms)
        try:
            await shown.wait_for(timeout=timeout_ms)
        except PlaywrightError:
            # A click on the input doesn't always open react-select's menu; the arrow key does.
            await control.press("ArrowDown")
            await shown.wait_for(timeout=timeout_ms)
        options = await _settled_options(control, timeout_ms)
    except PlaywrightError:
        options = []
    finally:
        await close_menus(page, timeout_ms)
    return [o for o in map(clean, options) if o]


_OPTIONS_JS = """(el, open) => {
  const id = el.getAttribute("aria-controls") || el.getAttribute("aria-owns");
  const box = (id && document.getElementById(id)) ||
    [...document.querySelectorAll(open)].filter((b) => b.checkVisibility()).pop();
  return [...box.querySelectorAll("[role=option]")].map(o => o.textContent);
}"""
_NOTHING = re.compile(r"^no (items|results|matches)\b", re.IGNORECASE)
_PROMPT = re.compile(r"^[-\s]*(?:select|choose|pick)\b|^-+$", re.IGNORECASE)
# How long a list showing only "Select One" is given to fill. CVS once took five seconds to
# fetch a language's levels, and a field read without its choices isn't read again.
_PROMPT_ONLY_MS = 10_000
# Between looks at a list that may still be growing.
SETTLE_POLL_S = 0.25


async def _settled_options(control: Locator, timeout_ms: float) -> list[str]:
    """The options once the list stops growing: CVS's Country list shows "Select One" at once
    and the countries a moment later."""
    loop = asyncio.get_running_loop()
    give_up = loop.time() + max(timeout_ms, _PROMPT_ONLY_MS) / 1000
    deadline = loop.time() + timeout_ms / 1000
    before: list[str] | None = None
    while True:
        options: list[str] = await control.evaluate(_OPTIONS_JS, OPEN_MENU.removesuffix(":visible"))
        # CVS's school search, empty, lists "No Items." as if it were one.
        options = [o for o in options if not _NOTHING.search(clean(o))]
        real = [o for o in options if clean(o) and not _PROMPT.search(clean(o))]
        if options and not real:
            if loop.time() >= give_up:
                return options
            # The choices get their own time to settle once they start to arrive.
            deadline = loop.time() + timeout_ms / 1000
        elif (options == before and real) or loop.time() >= deadline:
            return options
        before = options
        await asyncio.sleep(SETTLE_POLL_S)


# A menu that's going to close on Escape does so at once; one that won't isn't worth waiting on.
_CLOSE_MS = 1500
# Workday's own popup, whose list doesn't always count as an open listbox.
_POPUP = "[data-behavior-click-outside-close][data-popper-placement]:visible"
_FOCUS_IN_JS = "m => (m.matches('[tabindex]') ? m : m.querySelector('[tabindex]') || m).focus()"


async def close_menus(page: Page, timeout_ms: float) -> None:
    """A slow menu can open after the Escape; keep closing it so it can't cover other fields,
    or pass its options off as the next dropdown's."""
    menu = page.locator(f"{OPEN_MENU}, {_POPUP}").first
    # Three tries: a second list inside Workday's menu steps back out to the first on Escape.
    for _ in range(3):
        if await menu.count() == 0:
            return
        with contextlib.suppress(PlaywrightError):
            # Workday's popups hear Escape only with focus inside them.
            await menu.evaluate(_FOCUS_IN_JS)
        await page.keyboard.press("Escape")
        try:
            await menu.wait_for(state="hidden", timeout=min(timeout_ms, _CLOSE_MS))
            return
        except PlaywrightError:
            continue
    await _click_away(page, timeout_ms)


# Somewhere a click does nothing: not on a popup, nor on anything that takes one.
_CLEAR_SPOT_JS = """(popup) => {
  const taken = `${popup}, a, button, input, select, textarea, label, summary, iframe, [onclick],
    [tabindex]:not([tabindex="-1"]), [contenteditable], [role=button], [role=link], [role=option],
    [role=listbox], [role=checkbox], [role=radio], [role=switch], [role=tab], [role=treeitem],
    [role^=menuitem], [role=combobox]`;
  const w = window.innerWidth, h = window.innerHeight;
  for (const x of [4, w - 4, w / 2]) {
    for (const y of [h / 2, h / 4, (3 * h) / 4, 8, h - 8]) {
      const hit = document.elementFromPoint(x, y);
      if (hit && !hit.closest(taken) && getComputedStyle(hit).cursor !== "pointer") return [x, y];
    }
  }
  return null;
}"""


async def _click_away(page: Page, timeout_ms: float) -> None:
    """Cisco's search popups are deaf to Escape and close on a click anywhere else, the way
    their markup says; left open, one lies over the fields below and lends its "No Items." to
    the next search."""
    popups = page.locator(_POPUP)
    loop = asyncio.get_running_loop()
    for _ in range(await popups.count()):
        left = await popups.count()
        spot = await page.evaluate(_CLEAR_SPOT_JS, _POPUP.removesuffix(":visible"))
        if left == 0 or spot is None:
            return
        await page.mouse.click(*spot)
        give_up = loop.time() + min(timeout_ms, _CLOSE_MS) / 1000
        while await popups.count() >= left:
            if loop.time() >= give_up:
                return
            await asyncio.sleep(0.1)


async def extract_fields(
    page: Page,
    *,
    probe: bool = True,
    probe_timeout_ms: float = 2000,
    probe_within: str | None = None,
) -> list[FormField]:
    """The form's fields as they stand. `probe=False` skips opening closed dropdowns, for when
    only the current values matter; `probe_within` opens only those inside it, so a site's own
    menus, like Workday's account Settings, are never clicked."""
    raw: list[dict[str, Any]] = await page.evaluate(_script())
    for item in raw:
        if not probe or item["kind"] != "combobox" or item["options"]:
            continue
        if probe_within and not await _inside(page, item["key"], probe_within):
            continue
        item["options"] = await probe_options(page, item["key"], probe_timeout_ms)
    return normalize_fields(raw)


async def _inside(page: Page, key: str, within: str) -> bool:
    try:
        return bool(await page.locator(key).first.evaluate("(el, w) => !!el.closest(w)", within))
    except PlaywrightError:
        return False
