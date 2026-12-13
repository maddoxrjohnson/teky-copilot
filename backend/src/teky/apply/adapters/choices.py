import asyncio
import json
import re
from collections.abc import Sequence
from datetime import date, datetime

from playwright.async_api import Locator, Page

from teky.apply.adapters.base import TEXT_KINDS, FillError
from teky.apply.form import OPEN_MENU, FormField, clean
from teky.apply.sheet import PATH, equal_option, pick_option


async def menu_for(page: Page, control: Locator) -> Locator:
    owned = await control.get_attribute("aria-controls") or await control.get_attribute("aria-owns")
    if owned:
        return page.locator(f"[id={json.dumps(owned)}]")
    return _open_menu(page)


def _open_menu(page: Page) -> Locator:
    # Not every combobox points at its menu with aria-controls; the open menu is the one shown,
    # and a popup opened last sits last on the page.
    return page.locator(OPEN_MENU).last


_DIGITS = re.compile(r"\D")
# A box hidden from view (clipped to nothing, or 1px) behind a label drawn in its place, the way
# Recruitee styles its radios: a click can't land on it, but one on its label does.
_DRAWN_BY_LABEL_JS = """(el) => {
  const box = el.getBoundingClientRect();
  return (box.width <= 1 || box.height <= 1) && el.labels.length > 0;
}"""


async def set_checked(control: Locator, checked: bool) -> None:
    if await control.is_checked() == checked:
        return
    if await control.evaluate(_DRAWN_BY_LABEL_JS):
        label = control.locator("xpath=ancestor::label")
        if not await label.count():
            # Looked up in the control's own document, which may be a frame's, not the page's.
            label = control.locator("xpath=ancestor::*[last()]").locator(
                f"label[for={json.dumps(await control.get_attribute('id'))}]"
            )
        await label.first.click()
        if await control.is_checked() == checked:
            return
    await control.set_checked(checked)


def first_choice(value: str | list[str]) -> str:
    if isinstance(value, str):
        return value
    if len(value) != 1:
        raise FillError(f"expected one choice, got {value}")
    return value[0]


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


async def scrolled_to(menu: Locator, name: str) -> Locator:
    item = _choice_in(menu, name)
    for _ in range(_MAX_SCROLLS):
        if await item.count():
            break
        if not await menu.evaluate(_SCROLL_JS, False):
            break
        await asyncio.sleep(0.1)
    return item


async def all_choices(menu: Locator) -> list[str]:
    seen: dict[str, None] = {}
    await menu.evaluate(_SCROLL_JS, True)
    for _ in range(_MAX_SCROLLS):
        await asyncio.sleep(0.1)
        for text in await menu.locator("[role=option]").all_inner_texts():
            seen.setdefault(clean(text), None)
        if not await menu.evaluate(_SCROLL_JS, False):
            break
    # Back at the top: a choice looked for next is found by scrolling down from there.
    await menu.evaluate(_SCROLL_JS, True)
    return [t for t in seen if t]


def _choice_in(menu: Locator, name: str) -> Locator:
    # Workday names its menu items "Job Boards not checked"; the label alone is the choice.
    labelled = menu.locator(f"[role=option]:has([data-automation-label={json.dumps(name)}])")
    # A label padded with spaces ("Job Board ") matches neither of those. Built from the menu,
    # not the page, so it works in a menu inside a frame.
    padded = menu.locator("[role=option]").filter(
        has_text=re.compile(rf"^\s*{re.escape(name)}\s*$")
    )
    return labelled.or_(menu.get_by_role("option", name=name, exact=True)).or_(padded).first


async def option_control(page: Page, field: FormField, option: str) -> Locator:
    index = field.options.index(option)
    if field.option_keys:
        keyed = page.locator(field.option_keys[index])
        # Workday redraws a group under new ids; it keeps the order, so its place still holds.
        if await keyed.count():
            return keyed
    return page.locator(field.key).nth(index)


def option_for(
    field: FormField,
    value: str,
    *,
    exact: bool = False,
    partial: bool = False,
    names: Sequence[str] = (),
    equal: bool = False,
) -> str:
    if value in field.options:
        return value
    if PATH in value:
        # "Job Boards > LinkedIn": only the first step is among the options read off the page.
        first, rest = value.split(PATH, 1)
        chosen = option_for(field, first, exact=exact)
        # Only a menu has a second step; an answer saved with one for a fixed list drops it.
        return f"{chosen}{PATH}{rest}" if field.kind == "combobox" else chosen
    if names or equal:
        # A row is only taken when it is the value or one of its other names.
        option = equal_option(field.options, [value, *names])
    else:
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


def same_value(field: FormField, expected: str | list[str], actual: str | list[str] | None) -> bool:
    if field.kind == "checkbox":
        return sorted(expected) == sorted(actual or [])
    if field.kind in TEXT_KINDS:
        return _same_text(field, expected, actual)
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


def _same_text(field: FormField, expected: str | list[str], actual: str | list[str] | None) -> bool:
    if field.kind == "tel" and isinstance(expected, str) and isinstance(actual, str):
        # Phone boxes reformat what's typed into them: "(540) 555-0187" shows as "540 555 0187".
        return _same_phone(expected, actual)
    if isinstance(expected, str) and isinstance(actual, str) and expected != actual:
        # Date boxes reformat what's typed too: "May 19, 2027" shows as "05/19/2027".
        day = _calendar_date(expected)
        return (
            day is not None and not _day_or_month_first(expected) and day == _calendar_date(actual)
        )
    return expected == actual


def _same_phone(expected: str, actual: str) -> bool:
    typed, shown = _DIGITS.sub("", expected), _DIGITS.sub("", actual)
    if typed == shown:
        return True
    # A box that writes the number as E.164 adds the US country code; only that "+1" counts.
    return any(
        raw.lstrip().startswith("+1") and len(digits) == 11 and digits[1:] == other
        for raw, digits, other in ((actual, shown, typed), (expected, typed, shown))
    )


# Numeric slash dates are read as US month/day; Teky fills US forms.
_DATE_FORMATS = (
    "%B %d, %Y",
    "%B %d %Y",
    "%d %B %Y",
    "%b %d, %Y",
    "%b %d %Y",
    "%d %b %Y",
    "%m/%d/%Y",
    "%Y-%m-%d",
)


def _day_or_month_first(text: str) -> bool:
    # "5/6/2027" could be read either way, so a box showing it back can't be trusted to agree.
    parts = text.strip().split("/")
    return len(parts) == 3 and parts[0] != parts[1] and int(parts[0]) <= 12 and int(parts[1]) <= 12


def _calendar_date(text: str) -> date | None:
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(text.strip(), fmt).date()
        except ValueError:
            continue
    return None


def matching_lines(text: str, pattern: re.Pattern[str]) -> str | None:
    lines = [line.strip() for line in text.splitlines() if pattern.search(line)]
    return " ".join(lines)[:500] or None
