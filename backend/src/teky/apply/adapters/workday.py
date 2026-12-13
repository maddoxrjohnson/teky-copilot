"""Workday: an account per company, then a form spread over several pages.

The pages are filled one at a time and left with Workday's own Next button, so its checks run
the way they do for a person. The fields of every page are kept under that page's title, which
makes the whole wizard one form to review.
"""

import asyncio
import contextlib
import re
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any, ClassVar
from urllib.parse import urlsplit

import structlog
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Locator, Page, Response

from teky.apply.adapters.base import (
    SERVER_ERROR,
    EmailCheck,
    FillError,
    FillReport,
    StepError,
    SubmitResult,
    host,
)
from teky.apply.adapters.choices import (
    all_choices,
    first_choice,
    matching_lines,
    menu_for,
    option_for,
    scrolled_to,
)
from teky.apply.adapters.generic import (
    _NOTHING_FOUND,
    CLOSED_POSTING,
    SITE_HEADINGS,
    SITE_UNAVAILABLE,
    _pick_place,
)
from teky.apply.adapters.waiting import appears, moved_on, until
from teky.apply.adapters.workday_account import (
    ALREADY_APPLIED,
    SIGN_IN_FAILED,
    VERIFY_EMAIL,
    VERIFY_EMAIL_SENT_HELP,
    WORKDAY_ACCOUNT,
    reset_waiting,
)
from teky.apply.adapters.workday_sign_in import (
    _APPLIED_WORDS,
    _AUTH,
    _ERRORS,
    _STEP,
    LEFT,
    NO_ANSWER,
    OWN_SIGN_IN,
    Accounts,
    Login,
    WorkdaySignIn,
    tenant_key,
)
from teky.apply.answers.source import FALLBACK_SOURCES, asks_source
from teky.apply.entries import major_aliases
from teky.apply.escalation import CONFIRMATION, read_signals
from teky.apply.form import FormField, clean, close_menus, extract_fields, probe_options
from teky.apply.sheet import PATH, Answer, Documents, equal_option, norm, pick_option

__all__ = [
    "LEFT",
    "NOT_AT_REVIEW",
    "NO_ANSWER",
    "OWN_SIGN_IN",
    "STEP_SEPARATOR",
    "WORKDAY_HOSTS",
    "Accounts",
    "Login",
    "WorkdayAdapter",
    "tenant_key",
]

log = structlog.get_logger()

WORKDAY_HOSTS = ("myworkdayjobs.com", "myworkdaysite.com", "myworkday.com")
# Between a page's title and the field's selector in a key: "My Information :: #input-3".
STEP_SEPARATOR = " :: "
WORKDAY_BUSY = "Workday is rate-limiting us right now; try again later"
NOT_AT_REVIEW = "not on Workday's review page, so there's nothing to submit yet"


def _aid(*ids: str) -> str:
    return ", ".join(f'[data-automation-id="{i}"]' for i in ids)


_APPLY = '[data-automation-id="adventureButton"]:visible'
# The only way in Teky takes. "Autofill with Resume" and "Use My Last Application" fill the
# form from Workday's own guesses, and the LinkedIn and Indeed options are never used.
_MANUAL = '[data-automation-id="applyManually"]:visible'
_FLOW = _aid("applyFlowPage")
# CVS lists a page's errors by each field instead, under its "Errors Found" banner.
_STEP_ERRORS = f'{_ERRORS}, [data-automation-id="inputAlert"]:visible'
# A failed save on Next shows only this banner item ("Error - Page Error"), with no field alert.
_PAGE_ERRORS = '[data-automation-id="errorHeading"] li:visible'
_NEXT = (
    '[data-automation-id="pageFooterNextButton"]:visible,'
    ' [data-automation-id="bottom-navigation-next-button"]:visible'
)
_SUBMIT = f'{_NEXT}, [data-automation-id="pageFooterSubmitButton"]:visible'
_LOADING = '[data-automation-id="applyFlowLoadingPage"]:visible'
# A section still drawing says "Loading" over a skeleton; its classes are hashed, so match the text.
_SECTION_LOADING = f'{_FLOW} [role=group] :text-is("Loading"):visible'
_QUESTION = f'{_FLOW} [data-automation-id^="formField-"]:visible'
# How long a step with a footer but no questions yet gets to draw some.
_QUESTIONS_S = 5
# Entries Workday adds itself when it reads the resume.
_ENTRIES = '[data-automation-id^="workExperience-"], [data-automation-id^="education-"]'
_UPLOADED = (
    '[data-automation-id^="file-upload-item"], [data-automation-id="file-upload-successful"]'
)
_UPLOADED_NAME = '[data-automation-id="file-upload-item-name"]'
_DATE_WRAPPER = "[data-automation-id=dateInputWrapper]"
_DATE_PARTS = "input[data-automation-id^=dateSection][data-automation-id$=-input]"

# The text extract_fields.js reads for a chosen pill.
_CHIP_LABEL_JS = "c => c.getAttribute('data-automation-label') || c.textContent"
_AND_SPLIT = re.compile(r"\s+(?:and|&)\s+", re.IGNORECASE)

# On Review the same footer button submits, so Next is only clicked when it says it goes on.
_CONTINUE_TEXT = re.compile(r"next|continue|save (?:and|&) continue", re.IGNORECASE)
_SUBMIT_TEXT = re.compile(r"\bsubmit\b", re.IGNORECASE)
_REVIEW_TITLE = re.compile(r"\breview\b", re.IGNORECASE)
_SIGN_IN_STEP = re.compile(r"sign in|create account", re.IGNORECASE)
_SUBMITTED_WORDS = re.compile(
    r"application submitted|congratulations|thank(s| you) for applying", re.IGNORECASE
)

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
# Workday puts the marker on a leaf node inside the row, not on the row.
_CHARM = "[data-uxi-multiselectlistitem-hassidecharm=true]"
_SIDE_CHARM = f"[role=option]:has({_CHARM}), [role=option]{_CHARM}"
# A popup still spinning after its list request failed.
_BUSY_POPUP = "[data-behavior-click-outside-close][data-popper-placement]:visible [aria-busy=true]"
_SELECT_INPUT = "[data-uxi-widget-type=selectinput]"
# "Something went wrong. Please refresh the page and then try again." with an error code.
_WENT_WRONG = re.compile(r"something went wrong", re.IGNORECASE)
# A removed requisition: the page shell still answers 200 and only this message says it is gone.
_NOT_FOUND = re.compile(
    r"page you(?:['\u2019]re| are) looking for (?:doesn['\u2019]t|does not) exist", re.I
)
_NOT_FOUND_BOX = '[data-automation-id="errorMessage"]'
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
  // A lone checkbox's terms sit in a sibling of its field, which extraction never reads.
  let intro = null;
  const field = el.matches("input[type=checkbox]")
    ? el.closest("[data-automation-id^=formField-]")
    : null;
  for (let sib = field && field.previousElementSibling; sib;
       sib = sib.previousElementSibling) {{
    const text = sib.matches("[data-automation-id=instructionalText]")
      ? sib
      : sib.querySelector("[data-automation-id=instructionalText]");
    if (text) {{
      intro = (text.textContent || "").replace(/\\s+/g, " ").trim() || null;
      break;
    }}
    if (sib.matches("input, select, textarea, button") ||
        sib.querySelector("input, select, textarea, button")) break;
  }}
  return {{
    intro,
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


def _search_starts(names: Sequence[str]) -> list[str]:
    """Each name cut before its "and" or "&", for a list that spells the rest another way.
    Only to search with, never to pick by."""
    starts = []
    for name in names:
        head = _AND_SPLIT.split(name.strip(), maxsplit=1)[0].strip()
        if head != name.strip() and len(head.split()) >= 2:
            starts.append(head)
    return starts


def _is_rule_pick(pill: str, saved: str) -> bool:
    """A source pill the rule itself would pick: the saved path's last step, a fallback name,
    or the "Other" row it falls back to where the menu lists none of those."""
    names = [saved.rsplit(PATH, 1)[-1], *FALLBACK_SOURCES, "Other"]
    return pick_option([pill], names) is not None


def _kept_pill(value: str, current: str | list[str] | None, *, exact: bool) -> str | None:
    """The one pick a field already shows, when it is the answer or its family name. A value
    the site read off the resume, like "Computer Science and Engineering", is only kept when
    it is the answer itself."""
    wanted = [norm(w) for w in [value, *([] if exact else major_aliases(value))]]
    if isinstance(current, list) and len(current) == 1 and norm(current[0]) in wanted:
        return current[0]
    return None


@dataclass
class WorkdayAdapter(WorkdaySignIn):
    name: ClassVar[str] = "workday"
    steps: ClassVar[bool] = True
    search_on_enter: ClassVar[bool] = True
    partial_lists: ClassVar[bool] = True
    # Without a store Teky can't make or use an account, and stops at Workday's sign-in.
    accounts: Accounts | None = None
    page_timeout_ms: float = 30_000
    _entry: str = field(default="", init=False, repr=False)
    _waiting: EmailCheck | None = field(default=None, init=False, repr=False)
    _create_clicked: datetime | None = field(default=None, init=False, repr=False)
    _no_mail_help: str = field(default=VERIFY_EMAIL_SENT_HELP, init=False, repr=False)
    _problem: str | None = field(default=None, init=False, repr=False)
    _just_reset: bool = field(default=False, init=False, repr=False)
    _kept: set[str] = field(default_factory=set, init=False, repr=False)
    _refreshed: bool = field(default=False, init=False, repr=False)
    _page_error_retried: set[str] = field(default_factory=set, init=False, repr=False)
    _throttled: int | None = field(default=None, init=False, repr=False)

    @classmethod
    def matches(cls, url: str) -> bool:
        host = (urlsplit(url).hostname or "").lower()
        return any(host == d or host.endswith(f".{d}") for d in WORKDAY_HOSTS)

    async def open(self, page: Page, url: str) -> None:
        self._entry, self._waiting, self._problem = url, None, None
        self._refreshed = False
        self._page_error_retried = set()
        self._throttled = None
        self._create_clicked, self._no_mail_help = None, VERIFY_EMAIL_SENT_HELP

        def heard(response: Response) -> None:
            # A refused bootstrap call leaves the app on its splash, which looks like a page
            # that never opened. page.url is still the page before while a document arrives.
            if (
                response.status in (429, 503)
                and response.request.resource_type in ("document", "xhr", "fetch")
                and host(response.url) in {host(page.url), host(self._entry)}
            ):
                self._throttled = response.status

        page.on("response", heard)
        try:
            if await self._enter(page):
                await self._sign_in(page)
        finally:
            page.remove_listener("response", heard)

    async def _enter(self, page: Page) -> bool:
        """From the posting to the application's first page, whether that asks to sign in or
        not; False when the posting stops it first."""
        await self._goto(page, self.application_url(self._entry))
        apply, manual = page.locator(_APPLY), page.locator(_MANUAL)
        inside = page.locator(_AUTH).or_(page.locator(_STEP))
        gone = page.locator(_NOT_FOUND_BOX, has_text=_NOT_FOUND)
        down = page.locator(SITE_HEADINGS, has_text=SITE_UNAVAILABLE)
        stopped = (
            page.get_by_text(CLOSED_POSTING)
            .or_(page.get_by_text(_APPLIED_WORDS))
            .or_(gone)
            .or_(down)
        )
        if not await appears(apply.or_(manual).or_(inside).or_(stopped), self.page_timeout_ms):
            return False
        if await gone.count() and not await apply.or_(manual).or_(inside).count():
            return False
        if await apply.count() and not await inside.count():
            await self.pace()
            await apply.first.click()
            if not await appears(manual.or_(inside).or_(stopped), self.page_timeout_ms):
                return False
        if await manual.count():
            await self.pace()
            await manual.first.click()
            if not await appears(inside, self.page_timeout_ms):
                return False
        if await self._at_sign_in_step(page):
            # The progress bar is drawn a few seconds before the sign-in box under it.
            await appears(page.locator(_AUTH), self.page_timeout_ms)
        return True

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
                    await self._questions_drawn(page)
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

    async def _questions_drawn(self, page: Page) -> None:
        """Compassion's footer came before its questions, and a read in between found none and
        clicked Next. A step counts as drawn once its questions stop arriving, or after a few
        seconds where it has none."""
        if await self._at_review(page):
            return
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _QUESTIONS_S
        last = -1
        while loop.time() < deadline:
            count = await page.locator(_QUESTION).count()
            if count and count == last:
                return
            last = count
            await asyncio.sleep(0.25)

    async def add_entries(self, page: Page, wanted: Mapping[str, int]) -> list[str]:
        """My Experience's sections start empty, an Add button each: one click per job, school
        or language, so every entry the resume has gets a form of its own."""
        if not await self._on_step(page):
            return []
        await self._sections_drawn(page)
        short: list[str] = []
        for section in await self._sections(page, list(wanted)):
            need = wanted[section["name"]]
            have = section["entries"]
            while have < need:
                # Workday draws its own blank entry late; count again so it isn't doubled.
                now = {s["id"]: s["entries"] for s in await self._sections(page, [section["name"]])}
                have = max(have, now.get(section["id"], 0))
                if have >= need:
                    break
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

    async def _sections_drawn(self, page: Page) -> None:
        """Workday adds a blank first entry to some sections once the rest of the step has
        drawn, so entries counted while a section still says Loading are too few."""
        async for _ in until(self.page_timeout_ms / 1000):
            if not await page.locator(_SECTION_LOADING).count():
                return

    async def _sections(self, page: Page, names: list[str]) -> list[dict[str, Any]]:
        found: list[dict[str, Any]] = await page.evaluate(_SECTIONS_JS, names)
        return found

    async def _entries_after(self, page: Page, section: dict[str, Any], had: int) -> int | None:
        """The section's entries once the one just added is drawn; None if it never is."""
        async for _ in until(self.page_timeout_ms / 1000):
            now = {s["id"]: s["entries"] for s in await self._sections(page, [section["name"]])}
            if now.get(section["id"], 0) > had:
                return int(now[section["id"]])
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

    async def _closed(self, page: Page) -> bool:
        if await super()._closed(page):
            return True
        gone = page.locator(_NOT_FOUND_BOX, has_text=_NOT_FOUND)
        return not await self._form_shown(page) and bool(await gone.count())

    async def detect_blockers(self, page: Page) -> list[str]:
        # Only about opening: a later stop off a step is not this refusal's doing.
        throttled, self._throttled = self._throttled, None
        signals = await read_signals(page)
        blockers = await self._common_blockers(page, signals)
        if await page.evaluate(_SAYS_JS, _APPLIED_WORDS.pattern):
            blockers.append(ALREADY_APPLIED)
        if await page.locator(_AUTH).count():
            if self.accounts is None:
                blockers.append(WORKDAY_ACCOUNT)
            elif self._waiting is not None and self._waiting.reset:
                blockers.append(f"{SIGN_IN_FAILED}: {reset_waiting(self._waiting.tenant)}")
            elif self._waiting is not None:
                blockers.append(f"{VERIFY_EMAIL}: {self._no_mail_help}")
            elif not signals.captcha:
                blockers.append(self._problem or SIGN_IN_FAILED)
        elif not blockers and not await self._on_step(page):
            if throttled == 429:
                blockers.append(f"{WORKDAY_BUSY} (HTTP 429)")
            elif throttled:
                blockers.append(SERVER_ERROR.format(status=throttled))
            else:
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
                    update={
                        "key": key,
                        "label": label,
                        "section": item.section or step,
                        "help_text": item.help_text or where.get("intro"),
                    }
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

    async def uncover(self, page: Page, field: FormField) -> FormField | None:
        if not await self._on_step(page):
            return None
        prefix = f"{await self._step_title(page)}{STEP_SEPARATOR}"
        if not field.key.startswith(prefix):
            return None
        key = field.key.removeprefix(prefix)
        try:
            await self._drop_pills(page, field.model_copy(update={"key": key}), names=[])
        except (PlaywrightError, FillError):
            return None
        # The pill is off now, so a menu that won't open still leaves the field empty, not None.
        try:
            options = await probe_options(page, key, self.page_timeout_ms)
        except PlaywrightError:
            options = []
        return field.model_copy(
            update={"options": options, "current_value": None, "menu_before": []}
        )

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
            option = option_for(
                field,
                first_choice(answer.value),
                exact=exact,
                partial=True,
                names=[] if exact else answer.aliases,
                equal=answer.exact_name,
            )
            if [clean(c) for c in current] == [option]:
                return option
        if (
            field.kind == "combobox"
            and not field.options
            and isinstance(answer.value, str)
            and PATH not in answer.value
            and (kept := _kept_pill(answer.value, current, exact=exact)) is not None
        ):
            # A pill from an earlier run covers the box, so no options can be read behind it.
            return kept
        if (
            field.kind == "combobox"
            and isinstance(answer.value, str)
            and PATH not in answer.value
            and not asks_source(field)
            and field.options
            and pick_option(field.options, [answer.value]) is None
            and await page.locator(field.key).and_(page.locator(_SELECT_INPUT)).count()
        ):
            picked = await self._pick_from_popup(page, field, answer.value, current, exact=exact)
            if picked is not None:
                return picked
        if (
            field.kind == "combobox"
            and not field.options
            and isinstance(answer.value, str)
            # Only a saved menu path the rule walked, never his own answer.
            and PATH in answer.value
            and answer.source != "human"
            and isinstance(current, list)
            and len(current) == 1
            # A covered pill leaves no options, which asks_source takes for a search box.
            and asks_source(field.model_copy(update={"options": current}))
            and not exact
            and _is_rule_pick(current[0], answer.value)
        ):
            # The pill covers the search box, so the menu can't be read or searched; it is
            # the source rule's own pick from an earlier run.
            return clean(current[0])
        return await super()._fill_one(page, field, answer, files, current, exact=exact)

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
        if names:
            return await self._pick_school(page, field, value, current, names)
        try:
            return await super()._search_and_pick(page, field, value, current, names)
        except FillError:
            # A search with one match takes it as a pill on Enter and opens no list.
            value = value.rsplit(PATH, 1)[-1]
            picks = (await self._current(page)).get(field.key)
            if (
                isinstance(picks, list)
                and len(picks) == 1
                and _pick_place(picks, value, value.split(",", maxsplit=1)[0].strip())
            ):
                return clean(picks[0])
            raise

    async def _pick_school(
        self,
        page: Page,
        field: FormField,
        value: str,
        current: str | list[str] | None,
        names: Sequence[str],
    ) -> str:
        """School search: the box ends up holding the school by one of its names, or nothing. A
        search can come back "No Items." for a name the list spells another way, or Enter can
        take a lone match that is another school, so every exit clears what isn't the school."""
        value = value.rsplit(PATH, 1)[-1]
        control = page.locator(field.key)
        try:
            pills = current if isinstance(current, list) else await self._pills(page, field)
            if len(pills) == 1 and (kept := equal_option(pills, names)):
                return kept
            await self._drop_pills(page, field, names)
            if pills and (kept := equal_option(await self._pills(page, field), names)):
                return kept
            names_all = list(dict.fromkeys([value, *names]))
            terms = list(dict.fromkeys([*names_all, *_search_starts(names_all)]))
            for turn, term in enumerate(terms):
                if turn:
                    await self.pace()
                try:
                    options = await self._suggestions(page, control, term)
                except FillError:
                    # No list opened: Enter may have taken a lone match as a pill. A popup that
                    # opened late would cover the pill's x.
                    await close_menus(page, self.settle_ms)
                else:
                    texts = [clean(t) for t in await options.all_inner_texts()]
                    if not all(_NOTHING_FOUND.search(t) for t in texts):
                        choice = equal_option(texts, names)
                        if choice is not None:
                            await options.nth(texts.index(choice)).click()
                            await close_menus(page, self.settle_ms)
                            return choice
                        await close_menus(page, self.settle_ms)
                        await control.fill("")
                        continue
                    # "No Items." can still come with a pill Enter took a moment later.
                    await close_menus(page, self.settle_ms)
                    await asyncio.sleep(self.settle_ms / 1000)
                if kept := equal_option(await self._pills(page, field), names):
                    return kept
                await self._drop_pills(page, field, names)
                await control.fill("")
            raise FillError(f"no row is named {value!r}")
        except Exception:
            # Each step on its own, so one that fails doesn't leave a wrong school on the form.
            steps: list[Callable[[], Awaitable[object]]] = [
                lambda: close_menus(page, self.settle_ms),
                lambda: self._drop_pills(page, field, names),
                lambda: control.fill(""),
                lambda: close_menus(page, self.settle_ms),
            ]
            for step in steps:
                with contextlib.suppress(PlaywrightError, FillError):
                    await step()
            raise

    @staticmethod
    def _chips(page: Page, field: FormField) -> Locator:
        return (
            page.locator(field.key)
            .locator("xpath=ancestor::*[starts-with(@data-automation-id, 'formField-')][1]")
            .locator("[data-automation-id=selectedItem]")
        )

    async def _pills(self, page: Page, field: FormField) -> list[str]:
        """This field's chosen schools, read from its own chips so a search doesn't re-read the
        whole form."""
        labels = await self._chips(page, field).evaluate_all(f"cs => cs.map({_CHIP_LABEL_JS})")
        return [t for label in labels if (t := clean(label))]

    async def _drop_pills(self, page: Page, field: FormField, names: Sequence[str]) -> None:
        """Take off every chosen school that isn't one of the names, as a person would with its
        x. Workday keeps a wrong school on the form otherwise."""
        chips = self._chips(page, field)
        for _ in range(await chips.count() + 1):
            labels = [clean(await chip.evaluate(_CHIP_LABEL_JS)) for chip in await chips.all()]
            wrong = next((i for i, t in enumerate(labels) if not equal_option([t], names)), None)
            if wrong is None:
                return
            chip = chips.nth(wrong)
            charm = chip.locator("[data-automation-id=DELETE_charm]")
            if await charm.count():
                await charm.click()
            else:
                await chip.focus()
                if not await chip.evaluate("c => c.contains(document.activeElement)"):
                    break
                await page.keyboard.press("Delete")
            await asyncio.sleep(0.3)
            await self.pace()
        raise FillError("a school that isn't the right one could not be taken off")

    async def _pick_from_popup(
        self,
        page: Page,
        field: FormField,
        value: str,
        current: str | list[str] | None,
        *,
        exact: bool = False,
    ) -> str | None:
        """Field of Study: a popup whose rows are all there to read, though the tenant's list
        may not hold the major by name. None where the popup is empty until something is typed
        (it may say "No Items."), as School's is."""
        wanted = [norm(w) for w in [value, *([] if exact else major_aliases(value))]]
        if (kept := _kept_pill(value, current, exact=exact)) is not None:
            return kept
        control = page.locator(field.key)
        for attempt in range(2):
            await control.click()
            menu = await menu_for(page, control)
            try:
                await menu.locator("[role=option]").first.wait_for(timeout=self.settle_ms)
                break
            except PlaywrightError:
                # A list whose request failed spins for good; School's box is merely empty.
                failed = bool(field.options) or await page.locator(_BUSY_POPUP).count() > 0
                await close_menus(page, self.settle_ms)
                if not failed:
                    return None
                if attempt:
                    raise FillError("its list didn't load") from None
        try:
            rows = [r for r in await all_choices(menu) if norm(r).rstrip(".") != "no items"]
            if not rows:
                await close_menus(page, self.settle_ms)
                return None
            drawn = menu.locator("[role=option]")
            if "All" in rows and await menu.locator(_SIDE_CHARM).count() == await drawn.count():
                # Boeing's popup lists only "Partial List" and "All"; the real list is in "All".
                above = rows
                await (await scrolled_to(menu, "All")).click(timeout=self.settle_ms * 3)
                rows = await self._new_list(menu, above)
            # The refill after review takes only the reviewed value, word for word.
            if exact:
                choice = next((r for r in rows if norm(r) == wanted[0]), None)
            else:
                choice = pick_option(rows, [value, *major_aliases(value)], close=False)
            if choice is None:
                first = norm(value).split()[0] if norm(value) else ""
                near = [r for r in rows if norm(r).split()[:1] == [first]][:8]
                raise FillError(
                    f"{value!r} isn't in its list of {len(rows)}; "
                    f"nearest: {', '.join(near) or 'none'}"
                )
            await (await scrolled_to(menu, choice)).click(timeout=self.settle_ms * 3)
        except (PlaywrightError, FillError):
            # Left open, the popup covers the entry's later fields and the step's buttons.
            await close_menus(page, self.settle_ms)
            raise
        await close_menus(page, self.settle_ms)
        return choice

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
        return await super()._read_back(page, field, current)

    async def _upload_name(self, page: Page, field: FormField) -> Locator:
        # Workday empties the input once the file is up and lists it by name instead.
        shown = page.locator(_UPLOADED_NAME)
        return shown if await shown.count() else page.locator(_UPLOADED)

    async def _attach(self, page: Page, field: FormField, path: Path) -> str:
        # A draft from an earlier visit keeps its upload; a second copy would sit beside it.
        if await page.locator(_UPLOADED).filter(has_text=path.name).count():
            return path.name
        await page.locator(field.key).set_input_files(path)
        await appears(page.locator(_UPLOADED).filter(has_text=path.name), self.settle_ms)
        return path.name

    async def upload_shown(self, page: Page, field: FormField, filename: str) -> bool:
        shown = page.locator(_UPLOADED)
        if not await shown.count():
            return True
        return bool(await shown.filter(has_text=filename).count())

    async def _pick(
        self, page: Page, control: Locator, option: str, fallbacks: Sequence[str] = ()
    ) -> str:
        picked = await super()._pick(page, control, option, fallbacks)
        # Multi-select prompts stay open after a pick, over the fields below them.
        await close_menus(page, self.settle_ms)
        return picked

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

        async def moved() -> bool:
            if await self._on_step(page) and await self._step_title(page) != title:
                await self._step_ready(page)
                return True
            return False

        page_level = False

        async def errors() -> list[str]:
            nonlocal page_level
            found = [clean(t) for t in await page.locator(_STEP_ERRORS).all_inner_texts()]
            if not found:
                found = [clean(t) for t in await page.locator(_PAGE_ERRORS).all_inner_texts()]
                page_level = bool(found)
            return found

        async def wait_for_move() -> None:
            await moved_on(
                page,
                moved,
                errors,
                timeout_ms=self.page_timeout_ms,
                settle_ms=self.settle_ms,
                kept=f"Workday kept {title}",
                stuck=f"Workday didn't move on from {title}",
            )

        try:
            await wait_for_move()
        except StepError:
            # A save Workday itself failed names no field; once per step, try Next again.
            if not page_level or title in self._page_error_retried:
                raise
            self._page_error_retried.add(title)
            if await self._at_review(page) or not await button.count():
                raise
            if not _CONTINUE_TEXT.fullmatch(clean(await button.first.inner_text())):
                raise
            await self.pace()
            await button.first.click()
            await wait_for_move()
        return True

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
