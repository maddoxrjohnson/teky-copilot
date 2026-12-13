import contextlib
import functools
import re
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, ClassVar
from urllib.parse import urlsplit

import structlog
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Locator, Page, Response

from teky.apply.adapters.base import (
    RESEND_S,
    EmailCheck,
    FieldFill,
    FillError,
    FillReport,
    host,
)
from teky.apply.adapters.choices import first_choice
from teky.apply.adapters.generic import GenericAdapter, check_only_among, check_sole_row
from teky.apply.adapters.waiting import appears, moved_on, until
from teky.apply.answers import US_STATES
from teky.apply.answers.source import asks_where_found
from teky.apply.browser import untraced
from teky.apply.entries import Job, School, degree_aliases, degree_option, month_index
from teky.apply.escalation import read_signals
from teky.apply.form import FormField, clean, extract_fields
from teky.apply.sheet import (
    Answer,
    Documents,
    FileRef,
    equal_option,
    name_key,
    norm,
    school_option,
)

log = structlog.get_logger()

ORACLE_EMAIL_GATE = (
    "Oracle asks for your email and terms consent before the form; "
    "finish this one in your own browser"
)
ORACLE_TERMS = (
    "Oracle's email page has a terms and conditions box, and your Settings don't let Teky "
    "tick terms boxes; finish this one in your own browser"
)
ORACLE_REFUSED = (
    "The employer's Oracle site refused Teky's automated sign-in at the email page; "
    "finish this one in your own browser"
)
# Applying from his own browser meets the same redirect, so the way on is the employer's.
ORACLE_INTERNAL = (
    "The employer's Oracle site knows your email as one of its own workers' and sends it to "
    "its employee sign-in instead of the application; if you work there, apply through that "
    "sign-in, otherwise ask the employer to let this email apply as an outside candidate"
)
ORACLE_CAPTCHA = "Oracle's email page wants a CAPTCHA solved; finish this one in your own browser"
# Followed by the error Oracle showed.
ORACLE_ESIGN = "Oracle wants your e-signature on the last step; sign it in your own browser"
# Followed by the labels still empty.
ORACLE_UNFINISHED = "Oracle's form still has required fields empty"
ORACLE_UNDRAWN = (
    "Oracle's form never finished loading, so Teky couldn't read all of it; "
    "finish this one in your own browser"
)
ORACLE_GATE_ERROR = "Oracle showed an error after taking the email"
# Followed by the address the code went to.
ORACLE_CODE = "Oracle emailed a code to"
_PATH = "/hcmUI/CandidateExperience/"
_GATE_PATH = re.compile(r"/hcmUI/CandidateExperience/.+/apply/email")
_GATE = "quick-email-verification-form, input[name=primary-email], #legal-disclaimer-checkbox"
_EMAIL = "input[name=primary-email]"
_TERMS = "#legal-disclaimer-checkbox"
# The tick box Oracle draws over the hidden checkbox; the label's link opens the terms instead.
_TERMS_TICK = "label[for=legal-disclaimer-checkbox] .apply-flow-input-checkbox__button"
_GATE_NEXT = "button[type=submit][aria-label=Next]"
# A CAPTCHA drawn inside Oracle's <captcha> slot, which is always there but empty unless on.
_CAPTCHA = "captcha *"
_PIN = "input[id^=pin-code-]"
_VERIFY = "button.apply-flow-dialog__button--primary"
_RESEND = "button.pin-code-form__action-button"
_ERROR_TOAST = "li.cx-notifications__item--error"
_TOKENS = "/recruitingCEVerificationTokens"
# The whole body of the verification's 400 for an email that is one of the employer's workers'.
_INTERNAL = "ORA_IRC_INTERNAL_CANDIDATE"
_SECTION = re.compile(r"/apply/section/(\d+)")
_STEP_HEADER = "h1"
# Every section has one of these once it is drawn; the address changes before that.
_PAGINATION = "[data-qa=applyFlowPaginationNextButton], button.apply-flow-pagination__submit-button"
# Signed with his full name from his profile only (his call 12-10), never a drafted answer.
_ESIGN = ".esign-form"
_SIGNED_BY = ("profile", "human")
# Labels of the shown required boxes still empty, of required tick and pill groups with nothing
# picked, and of rows Oracle marked invalid: on the last step those of earlier steps too, which
# Oracle keeps in the page hidden. Oracle draws each label as "labelText-<control id>" and marks
# a required group only by its label's class.
_UNFINISHED_JS = """([skip, invalidSkip, submit]) => {
  const label = (el) => {
    const id = el.id || el.querySelector("[id]")?.id || "";
    const text = document.getElementById("labelText-" + id) || el.closest(".input-row")
      ?.querySelector("[id^=labelText-], label");
    return (text?.textContent || el.getAttribute("aria-label") || el.name || "").trim()
      || "an unlabelled required field";
  };
  const empty = [...document.querySelectorAll(
      "input[required], input[aria-required=true], select[required], textarea[required], "
      + "textarea[aria-required=true]")]
    .filter((el) => !["hidden", "file", "checkbox", "radio"].includes(el.type))
    .filter((el) => !el.closest(skip) && el.offsetParent && !el.value.trim());
  // A row is a group when ticks are all it holds; one holding a box too is that box's.
  const own = (row, selector) => [...row.querySelectorAll(selector)]
    .filter((el) => el.closest(".input-row") === row && !el.closest(skip));
  const unpicked = [...document.querySelectorAll(".input-row")]
    .filter((row) => !row.closest(skip) && row.offsetParent)
    .filter((row) => {
      const ticks = own(row, "input[type=checkbox], input[type=radio], button[role=radio]");
      return ticks.length
        && !own(row, "input:not([type=checkbox]):not([type=radio]):not([type=hidden]), "
          + "select, textarea").length
        && (own(row, ".input-row__label--required").length
          || ticks.some((t) => t.required || t.getAttribute("aria-required") === "true"))
        && !ticks.some((t) => t.checked || t.getAttribute("aria-checked") === "true");
    })
    .map((row) => row.querySelector("[id^=labelText-], [role=radiogroup], label") || row);
  const last = !!document.querySelector(submit);
  const invalid = [...document.querySelectorAll(".input-row--invalid")]
    .filter((row) => !row.closest(invalidSkip) && (last || row.offsetParent));
  return [...new Set([...empty, ...unpicked, ...invalid].map(label))];
}"""
# Oracle's single-choice questions, drawn as pills no other control stands behind. Those in an
# Add sub-form belong to the entry it adds; Title is never his to pick (nothing of his says).
_PILLS_JS = """(skip) => [...document.querySelectorAll("ul[role=radiogroup]")].flatMap((group) => {
  const holder = group.closest("[data-qa]");
  if (!holder || !group.offsetParent || group.closest(skip)) return [];
  const key = `[data-qa="${holder.dataset.qa.replace(/["\\\\]/g, "\\\\$&")}"] ul[role=radiogroup]`;
  if (document.querySelectorAll(key).length !== 1) return [];
  const row = group.closest(".input-row");
  const pills = [...group.querySelectorAll(":scope > li > button[role=radio]")];
  const picked = pills.find((pill) => pill.getAttribute("aria-checked") === "true");
  const name = (pill) => pill.querySelector(".cx-select-pill-name")?.textContent ?? "";
  return [{
    key,
    label: group.getAttribute("aria-label")
      || row?.querySelector("[id^=labelText-]")?.textContent || "",
    required: !!row?.querySelector(".input-row__label--required"),
    options: pills.map(name),
    optionKeys: pills.map((_, i) => `${key} > li:nth-child(${i + 1}) > button[role=radio]`),
    value: picked ? name(picked) : null,
  }];
})"""
_TITLE = "[data-qa=title]"
# What Oracle says under each box's row it marked invalid; null for a row it didn't.
_INVALID_JS = """(keys) => keys.map((key) => {
  let row = null;
  try { row = document.querySelector(key)?.closest(".input-row"); } catch (e) { return null; }
  if (!row || !row.classList.contains("input-row--invalid")) return null;
  return row.querySelector(".input-row__validation")?.textContent || "";
})"""
# Oracle checks a box as it's left; a mark it puts up comes within this.
_CHECK_S = 0.4
# Job Specific Questions, where a pick can draw a details box under its question.
_QUESTIONS = ".apply-flow-block--disqualification-questions"
ORACLE_INVALID = "Oracle marked it invalid"
# Oracle's link boxes (Link 1, Link 2, ...) take a link only with its scheme.
_SITE_LINK = re.compile(r"\bsiteLink-\d+")
_SCHEME = re.compile(r"^[a-z][a-z0-9+.-]*://", re.IGNORECASE)


# Oracle's own select: a box that filters a grid of rows drawn only while it's open.
_CX_SELECT = "input.cx-select-input[role=combobox]"
_ROWS = "[role=row] .cx-select__list-item--content"
_PHONE = "input[type=tel].phone-row__input"
_TYPING_MS = 100
# Never his to fill here: the resume import (Indeed, LinkedIn, a file that rewrites the form),
# the email locked to the one typed on the email page, and the SMS opt-in.
_NOT_FILLED = (
    ".apply-flow-block--profile-import, .communication-channel__email-control[readonly], "
    "[id^=af-checkbox-phonePreferredFlag]"
)
# Where he'd like to work or wouldn't: a home town is wrong there and rarely in the tenant's list
# of sites, so an optional one is left for him. Not in _NOT_FILLED, which must still report a
# tenant's required one left empty.
_LOCATION_PICKER = ".cx-locations-form__picker"
_CONTROL_JS = """(el, [cx, phone]) => el.matches(phone) ? "phone"
  : el.matches(cx) ? (el.name || "cx") : null"""
# The address boxes Oracle fills from the line-1 suggestion, in the order they're checked.
_ZIP, _CITY, _STATE, _COUNTY = "postalCode", "city", "region2", "region1"
_ADDRESS = ("addressLine1", "country", _ZIP, _CITY, _STATE, _COUNTY)
# Some tenants' ZIP and City lists name where each row lies, in this order ("00000,
# Springfield, Example, VA"; one tenant, 12-11), and picking one fills those boxes too. His
# answers for these say which row is his.
_ABOVE = {_ZIP: (_CITY, _COUNTY, _STATE), _CITY: (_COUNTY, _STATE), _COUNTY: (_STATE,)}
_DIAL_CODE = "phoneNumber"
_US = {norm(n) for n in ("United States", "United States of America", "USA", "US")}
_GONE = "the box isn't on the page any more"
ORACLE_OWN_COUNTY = "Oracle filled County itself from the ZIP; pick your county"
# A box that should be there answers at once; never Playwright's 30 s.
_LOOK_MS = 2000
# A list, the address boxes or a drawn section count as settled once unchanged this long.
_STEADY_S = 0.5
# Whether Oracle is still drawing the section, and what it shows so far. Submit or Next is up
# before the blocks are drawn, one by one (an edel tenant, 12-12: ~0.8 s): a loading skeleton
# stands in for Country, then for the address boxes until the country's address format comes.
# With no country picked, no address boxes come.
_DRAWING_JS = """() => {
  const shown = (el) => el.checkVisibility();
  const address = [...document.querySelectorAll(
      ".apply-flow-block--personal-information-address-v2")]
    .filter(shown)
    .some((block) => {
      const country = block.querySelector("input[name=country]");
      const boxes = !!block.querySelector(".address-form input");
      // Some tenants hide Country, and then the boxes come without it.
      return country ? !!country.value.trim() && !boxes : !boxes;
    });
  const loading = address
    || [...document.querySelectorAll(".skeleton, address-form-skeleton")].some(shown);
  const drawn = [...document.querySelectorAll("input, select, textarea, button")]
    .filter(shown)
    .map((el) => `${el.id || el.name}=${el.value}`);
  return [loading, drawn];
}"""
_ROWS_JS = """(grids, rows) => grids.length ? {
  busy: grids[0].getAttribute("aria-busy") === "true",
  rows: [...grids[0].querySelectorAll(rows)].map((r) => r.textContent),
} : null"""


# Step 2's Add tiles (by Oracle's content type: 129 experience, 106 education). Each opens a
# sub-form under it that Save turns into a saved card.
_ADD = "button[data-qa=add{}]"
# A saved entry's card; the sub-form open below it has one of its own, marked active.
_CARD = "article[data-qa=profileItem{}]:not(.apply-flow-profile-item-tile--active)"
# Each card's lines: its title (the Job Title or Major) and what else it shows. Oracle's
# subtitle is one text with the employer or school, a newline, then the dates entered
# ("05/2025 - 09/2026"), so each of those is a line of its own.
_CARD_LINES_JS = """(cards) => cards.map((card) => [...card.querySelectorAll(
    ".apply-flow-profile-item-tile__summary-content > "
    + ":not(.apply-flow-profile-item-tile__summary-validation)")]
  .flatMap((line) => line.textContent.split("\\n")).map((line) => line.trim()).filter(Boolean))"""
# A card's dates line, as Oracle writes it on an English site: "05/2025", "05/2025 - 09/2026"
# or "05/2025 - Present".
_CARD_DATES = re.compile(r"(\d{1,2})/(\d{4})(?: - (?:(\d{1,2})/(\d{4})|(Present)))?")
# The same lines, but none for a card Oracle still lists fields to fix on: that draft may hold
# anything, so it isn't taken for his entry.
_VALID_CARD_LINES_JS = f"""(cards) => ({_CARD_LINES_JS})(cards).map((lines, i) =>
  cards[i].classList.contains("apply-flow-profile-item-tile--invalid") ? null : lines)"""
_ITEMS = ".profile-item-container"
_SUB_FORM = ".profile-item-content--form"
_SAVE = "button[data-qa=profileItemInlineSaveButton].save-btn"
_CANCEL = "button.cancel-btn"
# Step 4's Source Name block, known by its title as its number is the tenant's own. Its Add
# sub-form's list is answered with the rest of the step, then saved or cancelled.
_BLOCKS_JS = """() => [...document.querySelectorAll("[id^=block-]")]
  .filter((block) => block.querySelector(".profile-item-container")
    && block.querySelector(".apply-flow-block")?.checkVisibility())
  .map((block) => [block.id, block.querySelector(".apply-flow-block__title")?.textContent
    || block.querySelector(".apply-flow-block__form-list")?.getAttribute("aria-label") || ""])"""
_SOURCE_LIST = 'input.cx-select-input[role=combobox][name*="source" i]'
_ADD_ANY = "button[data-qa^=add]"
# No saved source card was captured, so any card counts that isn't the open form's or a draft
# Oracle lists fields to fix on.
_SAVED_CARD = (
    "article.apply-flow-profile-item-tile:not(.apply-flow-profile-item-tile--active)"
    ":not(.apply-flow-profile-item-tile--invalid)"
)
_DRAFT_CARD = (
    "article.apply-flow-profile-item-tile--invalid:not(.apply-flow-profile-item-tile--active)"
)
# Which of these forms, if any, each box is in.
_IN_FORM_JS = """([keys, forms]) => keys.map((key) => {
  let el = null;
  try { el = document.querySelector(key); } catch (e) { return -1; }
  return el ? forms.findIndex((form) => el.closest(form)) : -1;
})"""
# Only these are saved into Oracle's draft before review: the source rule's pick, his saved
# answer or his own edit, never a drafted guess. The confidence is Teky's default minimum.
_SURE_SOURCES = ("default", "answer_bank", "human")
_SURE = 0.75
_MONTHS = (
    "January", "February", "March", "April", "May", "June", "July", "August", "September",
    "October", "November", "December",
)  # fmt: skip
_TICK = "label[for={}] .apply-flow-input-checkbox__button"

# Supporting Documents: each slot drops its file input once Oracle has the file and names the
# file on a button instead (seen on a real run's trace).
_SLOT_JS = """(el) => {
  const slot = el.closest("resume-upload-button, cover-letter-upload-button, "
    + "attachment-upload-button");
  const block = el.closest("[id^=block-]");
  if (!slot || !block) return null;
  const same = [...block.querySelectorAll(slot.localName)];
  return `[id="${block.id}"] ${slot.localName} >> nth=${same.indexOf(slot)}`;
}"""
_UPLOADED = ".attachment-upload-button__download"
# The demographic blocks, whose short lists are read for the answers to pick from.
_REGULATORY = ".apply-flow-block--diversity, .apply-flow-block--veteran"
# A demographic question's ticks: hidden boxes, one per option, under the row's own label.
_TICK_GROUP_JS = """(el, regulatory) => {
  const row = el.closest(".input-row[role=group][aria-labelledby]");
  if (!row || !el.closest(regulatory)) return null;
  if (!el.matches(".input-row__hidden-control[type=checkbox]")) return null;
  const by = row.getAttribute("aria-labelledby");
  const label = row.querySelector("[id^=labelText-]")?.textContent
    || document.getElementById(by)?.textContent || "";
  return {
    key: `.input-row[aria-labelledby="${by}"]`,
    label,
    required: !!row.querySelector(".input-row__label--required"),
    option: el.labels[0]?.querySelector(".apply-flow-input-checkbox__label")?.textContent
      || el.labels[0]?.textContent || "",
  };
}"""


def _section(url: str) -> str | None:
    match = _SECTION.search(urlsplit(url).path)
    return match.group(1) if match else None


def _is(text: str, names: Sequence[str]) -> bool:
    return bool(norm(text)) and norm(text) in {norm(n) for n in names}


def _head(row: str) -> str:
    return row.split(",", maxsplit=1)[0]


def _as_place(role: str, names: list[str]) -> list[str]:
    """His answer as a row's place may name it. A tenant's rows name a county bare, but only
    there is that form his: in the County box itself "Fairfax" can be a city apart from
    "Fairfax County"."""
    if role != _COUNTY:
        return names
    bare = re.sub(r"\s+(county|parish)\s*$", "", names[0].strip(), flags=re.IGNORECASE)
    return [*names, bare] if bare and bare != names[0].strip() else names


def _placed(
    label: str,
    names: Sequence[str],
    rows: Sequence[str],
    place: Sequence[Sequence[str] | None],
) -> str | None:
    """The one row naming the answer and then, place by place, ones that are his (None: he
    has no answer for it). Rows told apart only by a place he has no answer for (one ZIP in
    two counties) are never chosen between."""
    named = [r for r in rows if "," in r and _is(_head(r), names)]
    if not named:
        return None
    fits = [
        r
        for r in named
        if len(parts := r.split(",")[1:]) == len(place)
        and all(alts is None or _is(p, alts) for p, alts in zip(parts, place, strict=True))
    ]
    if len(fits) == 1:
        return fits[0]
    if fits:
        raise FillError(
            f"{label}: Oracle offers {names[0]!r} more than once ({'; '.join(fits)}) and "
            "nothing you saved says which is yours; pick it in your own browser"
        )
    raise FillError(
        f"{label}: Oracle lists {names[0]!r} only as {'; '.join(named)}, which doesn't fit "
        "the rest of your address; pick it in your own browser"
    )


def _carries(row: str, street: str, zip_code: str, cities: list[str], states: list[str]) -> bool:
    """Whether a suggestion row ("1 Example St, SPRINGFIELD, VIRGINIA, 00000") is his
    street with his ZIP, city and state."""
    parts = [norm(p) for p in row.split(",")]
    return (
        parts[0] == norm(street.split(",", maxsplit=1)[0])
        and norm(zip_code) in parts
        and any(norm(c) in parts for c in cities)
        and any(norm(s) in parts for s in states)
    )


def _failed(field: FormField, expected: str, error: str, actual: str | None = None) -> FieldFill:
    return FieldFill(
        field_key=field.key,
        label=field.label,
        kind=field.kind,
        expected=expected,
        actual=actual,
        error=error,
    )


def _job_card(job: Job) -> Callable[[list[str]], bool]:
    # The months _fill_job enters: a card dated otherwise is another stint, or his job with
    # dates that aren't his.
    entered = [(d.month, d.year) for d in (job.start, None if job.current else job.end) if d]

    named = {name_key(job.org), name_key(job.role)}

    def shows(lines: list[str]) -> bool:
        if not named <= {name_key(line) for line in lines}:
            return False
        # Anything else must be exactly his dates; a line it can't read may be other ones.
        others = [line for line in lines if name_key(line) not in named]
        if not entered:
            return not others
        if len(others) != 1 or not (dates := _CARD_DATES.fullmatch(others[0])):
            return False
        m1, y1, m2, y2, present = dates.groups()
        months = [(int(m1), int(y1))] + ([(int(m2), int(y2))] if m2 else [])
        return months == entered and bool(present) == job.current

    return shows


def _school_card(school: School) -> Callable[[list[str]], bool]:
    own = {name_key(n) for n in (school.name, *school.other_names)}
    # What else the card may show of it; a line that is none of these is another entry.
    about = {
        name_key(x) for x in (school.major, school.degree, *degree_aliases(school.degree)) if x
    }

    def shows(lines: list[str]) -> bool:
        keys = {name_key(line) for line in lines}
        return bool(keys & own) and keys - own <= about

    return shows


@dataclass(frozen=True)
class _Entry:
    label: str
    name: str
    shown_by: Callable[[list[str]], bool]
    fill: Callable[[str], Awaitable[None]]


@dataclass(frozen=True)
class _Source:
    label: str
    block: str

    @property
    def form(self) -> str:
        return f"{self.block} {_SUB_FORM}"

    @property
    def key(self) -> str:
        # The same on every visit, so a reviewed answer finds it again on approve.
        return f"{self.form} {_SOURCE_LIST}"


def _sure(answer: Answer | None) -> bool:
    return (
        answer is not None
        and answer.source in _SURE_SOURCES
        and answer.reused is None
        and answer.confidence >= _SURE
    )


class _NotSeen(FillError):
    """Oracle closed the form but shows no new card: it may have saved it anyway."""


def _month_names(when: date) -> list[str]:
    name = _MONTHS[when.month - 1]
    return [name, name[:3], f"{when.month:02d}", str(when.month)]


def _shown(answer: Answer) -> str:
    value = answer.value
    if isinstance(value, FileRef):
        return value.path.name
    return value if isinstance(value, str) else ", ".join(value)


def _with_scheme(field: FormField, answer: Answer) -> Answer:
    value = answer.value
    if not _SITE_LINK.search(field.key) or not isinstance(value, str) or not value.strip():
        return answer
    if _SCHEME.match(value.strip()):
        return answer
    return answer.model_copy(update={"value": f"https://{value.strip()}"})


@dataclass
class _Own:
    """A box Oracle's own scripts draw, filled here and read back once all are done."""

    field: FormField
    expected: str
    accepts: Callable[[str], bool]
    error: str | None = None


@dataclass
class OracleAdapter(GenericAdapter):
    """Oracle Cloud HCM Candidate Experience postings. Apply leads to an email page whose
    answer says what comes next: the form, a code emailed to the applicant, or a refusal."""

    name: ClassVar[str] = "oracle"
    steps: ClassVar[bool] = True
    submit_selector: ClassVar[str | None] = "button.apply-flow-pagination__submit-button"

    # The applicant's email, typed on the email page; without it Teky stops there.
    email: str | None = None
    tick_terms_boxes: bool = False
    page_timeout_ms: float = 30_000
    _problem: str | None = field(default=None, init=False, repr=False)
    _waiting: EmailCheck | None = field(default=None, init=False, repr=False)
    # Whether a new code was asked for: at most once, since each one voids the code before it.
    _resend_tried: bool = field(default=False, init=False, repr=False)
    _resent: bool = field(default=False, init=False, repr=False)
    # Oracle turned down the code Teky typed.
    _turned_down: bool = field(default=False, init=False, repr=False)
    # Whether this section has been filled since it was reached: Next never checks anything,
    # so what a filled section still lacks is reported then, and not on arrival.
    _filled: bool = field(default=False, init=False, repr=False)
    # Oracle was still drawing the section when it was first read. Decided then only: a later
    # read follows a fill, and what that fill brings up loading isn't the section undrawn.
    _undrawn: bool = field(default=False, init=False, repr=False)
    _section_read: bool = field(default=False, init=False, repr=False)
    # His resume's jobs and schools, added on the Experience step through Oracle's Add forms.
    _jobs: Sequence[Job] = field(default=(), init=False, repr=False)
    _schools: Sequence[School] = field(default=(), init=False, repr=False)
    # Jobs and schools that couldn't be added, reported with the section's next fill.
    _entries_failed: list[FieldFill] = field(default_factory=list, init=False, repr=False)
    # The step's where-found blocks, by their list's key, as last read.
    _sources: dict[str, _Source] = field(default_factory=dict, init=False, repr=False)
    # Each upload box's slot, found before the upload takes the box away.
    _slots: dict[str, str] = field(default_factory=dict, init=False, repr=False)
    # Each demographic list's rows, read once: fields are read again after every fill.
    _rows: dict[str, list[str]] = field(default_factory=dict, init=False, repr=False)

    @classmethod
    def matches(cls, url: str) -> bool:
        return host(url).endswith(".oraclecloud.com") and _PATH in urlsplit(url).path

    async def open(self, page: Page, url: str) -> None:
        self._problem = None
        self._waiting = None
        self._resend_tried = False
        self._resent = False
        self._turned_down = False
        self._filled = False
        self._undrawn = False
        self._section_read = False
        self._entries_failed = []
        self._slots = {}
        self._rows = {}
        await super().open(page, url)
        with contextlib.suppress(PlaywrightError):
            await page.wait_for_function(
                "([gate]) => location.pathname.includes('/apply/') || document.querySelector(gate)",
                arg=[_GATE],
                timeout=self.form_timeout_ms,
            )
        if self.email and await self._gate_shown(page) and await self._fill_gate(page, self.email):
            clicked_at = datetime.now(UTC)
            if await self._post(page, page.locator(_GATE_NEXT).first.click):
                await self._after_gate(page, clicked_at)

    async def _fill_gate(self, page: Page, email: str) -> bool:
        """Types the email and ticks the terms box if allowed; False when the page isn't the
        email page Teky knows, left for detect_blockers to report."""
        if not await appears(page.locator(_EMAIL), self.form_timeout_ms):
            return False
        if await self._captcha(page):
            self._problem = ORACLE_CAPTCHA
            return False
        if not await page.locator(_GATE_NEXT).count():
            return False
        terms = page.locator(_TERMS)
        if await terms.count() and not self.tick_terms_boxes:
            self._problem = ORACLE_TERMS
            return False
        box = page.locator(_EMAIL).first
        await box.fill("")
        await box.press_sequentially(email, delay=100)
        await self.pace()
        if await terms.count() and not await terms.first.is_checked():
            await page.locator(_TERMS_TICK).first.click()
            await self.pace()
            if not await terms.first.is_checked():
                return False
        return True

    async def _after_gate(self, page: Page, clicked_at: datetime) -> None:
        # The answer's ChallengeFlag says which comes next, but the page may move on before its
        # body can be read, so the page itself settles it. Nothing is tried a second time.
        async for _ in until(self.page_timeout_ms / 1000):
            with contextlib.suppress(PlaywrightError):
                if await self._form_drawn(page):
                    return
                if digits := await page.locator(_PIN).count():
                    self._waiting = EmailCheck(
                        tenant=host(page.url), since=clicked_at, digits=digits
                    )
                    return
                if problem := await self._toast(page):
                    self._problem = problem
                    return

    async def _form_drawn(self, page: Page) -> bool:
        return _section(page.url) is not None and bool(await page.locator(_PAGINATION).count())

    async def _toast(self, page: Page) -> str | None:
        """Oracle's error, after an answer that wasn't a refusal: quoted for the person."""
        texts = await page.locator(_ERROR_TOAST).all_inner_texts()
        if not (said := " ".join(t for t in map(clean, texts) if t)):
            return None
        return f"{ORACLE_GATE_ERROR}: {said}; finish this one in your own browser"

    async def _post(self, page: Page, click: Callable[[], Awaitable[None]]) -> bool:
        """Clicks and waits for Oracle's verification answer; False when none came or it was a
        refusal, which is noted."""
        try:
            async with page.expect_response(
                lambda r: _TOKENS in urlsplit(r.url).path and r.request.method == "POST",
                timeout=self.page_timeout_ms,
            ) as caught:
                await click()
            response: Response = await caught.value
        except PlaywrightError:
            self._problem = await self._toast(page)
            return False
        if not response.ok:
            # A block page in front of Oracle answers with HTML, not the REST layer's JSON.
            self._problem = ORACLE_REFUSED
            with contextlib.suppress(PlaywrightError):
                if (await response.text()).strip() == _INTERNAL:
                    self._problem = ORACLE_INTERNAL
                    # Oracle's script leaves for the employee sign-in as soon as this comes,
                    # and nothing may read the page until it has got there.
                    await page.wait_for_url(
                        lambda url: _PATH not in urlsplit(url).path, timeout=self.page_timeout_ms
                    )
            return False
        return True

    async def _captcha(self, page: Page) -> bool:
        return bool(await page.locator(_CAPTCHA).count() or (await read_signals(page)).captcha)

    async def email_check(self, page: Page) -> EmailCheck | None:
        if self._waiting is None or not await page.locator(_PIN).count():
            return None
        return self._waiting

    async def resend_code(self, page: Page) -> datetime | None:
        # A button that won't click is a code that never came, not a crashed prepare.
        if self._resend_tried or self._waiting is None:
            return None
        self._resend_tried = True
        button = page.locator(_RESEND).first
        with contextlib.suppress(PlaywrightError):
            if not await button.is_visible():
                return None
            await self.pace()
            asked = datetime.now(UTC)
            # Within the time the code wait keeps for it, the pause before included.
            await button.click(timeout=(RESEND_S - 1) * 1000)
            self._resent = True
            return asked
        return None

    async def verify_email(self, page: Page, proof: str) -> None:
        boxes = page.locator(_PIN)
        if not proof.isdigit() or await boxes.count() != len(proof):
            raise FillError("the emailed code doesn't fit Oracle's code boxes")
        async with untraced(page, proof):
            for index, digit in enumerate(proof):
                await boxes.nth(index).press_sequentially(digit, delay=100)
            await self.pace()

            async def verify() -> None:
                await page.locator(_VERIFY).first.click()

            sent = await self._post(page, verify)
        # A turned-down code isn't the site refusing Teky; the code page is left for a person.
        self._problem = None
        if sent:
            async for _ in until(self.page_timeout_ms / 1000):
                with contextlib.suppress(PlaywrightError):
                    if await self._form_drawn(page):
                        self._waiting = None
                        return
        self._turned_down = True
        raise FillError("Oracle didn't take the emailed code")

    async def fields(self, page: Page) -> list[FormField]:
        if await self._gate_shown(page):
            return []
        if not self._section_read:
            self._section_read = True
            await self._wait_drawn(page)
        # Oracle's lists are grids of rows the generic probe can't read, so it only spent
        # seconds on each; and an address list's rows depend on the boxes above it.
        fields = await extract_fields(page, probe=False)
        kept = [f for f in fields if not await self._left_alone(page, f)]
        kept = await self._with_sources(page, kept)
        # An Add sub-form left open (one that wouldn't save or cancel) isn't the step's to
        # answer: nothing typed there counts until saved, and Oracle's autosave keeps it.
        inside: list[int] = await page.evaluate(_IN_FORM_JS, [[f.key for f in kept], [_SUB_FORM]])
        kept = [f for f, i in zip(kept, inside, strict=True) if i < 0 or f.key in self._sources]
        kept = [await self._with_rows(page, f) for f in await self._tick_groups(page, kept)]
        return kept + await self._pills(page)

    async def _wait_drawn(self, page: Page) -> None:
        # Once undrawn, a section stays so: what was skipped then isn't read again, and it
        # isn't waited on twice.
        if not self._undrawn and not await self._drawing_done(page):
            self._undrawn = True
            log.warning("apply.oracle_undrawn")

    async def _drawing_done(self, page: Page) -> bool:
        """Waits for Oracle to draw the whole section; False if part of it was still loading
        when the time ran out. One that keeps changing without anything loading counts as
        drawn."""
        before: list[Any] | None = None
        steady = 0.0
        loading = True
        async for _ in until(self.page_timeout_ms / 1000, every=0.1):
            with contextlib.suppress(PlaywrightError):
                now: list[Any] = await page.evaluate(_DRAWING_JS)
                steady = steady + 0.1 if now == before else 0.0
                before = now
                loading = bool(now[0])
                if not loading and steady >= _STEADY_S:
                    return True
        return not loading

    async def _tick_groups(self, page: Page, fields: list[FormField]) -> list[FormField]:
        """Oracle's demographic ticks, each read as a box of its own, made one field per
        question, so the question is what gets answered."""
        out: list[FormField | dict[str, Any]] = []
        groups: dict[str, dict[str, Any]] = {}
        for f in fields:
            found: dict[str, Any] | None = None
            if f.kind == "checkbox":
                with contextlib.suppress(PlaywrightError):
                    found = await page.locator(f.key).first.evaluate(
                        _TICK_GROUP_JS, _REGULATORY, timeout=_LOOK_MS
                    )
            if found is None:
                out.append(f)
                continue
            group = groups.get(found["key"])
            if group is None:
                group = groups[found["key"]] = found | {"members": []}
                out.append(group)
            group["members"].append((clean(found["option"]), f))
        return [
            item
            if isinstance(item, FormField)
            else FormField(
                key=item["key"],
                label=clean(item["label"]),
                kind="checkbox",
                required=item["required"],
                options=[o for o, _ in item["members"]],
                option_keys=[m.key for _, m in item["members"]],
                current_value=[o for o, m in item["members"] if m.current_value],
                section=item["members"][0][1].section,
            )
            for item in out
        ]

    async def _with_rows(self, page: Page, field: FormField) -> FormField:
        """A demographic list with what it offers, which its answer has to be one of."""
        if field.kind != "combobox" or field.options or field.key in self._sources:
            return field
        if rows := self._rows.get(field.key):
            return field.model_copy(update={"options": rows})
        # One already answered is left shut: opening it is only to answer it.
        if field.current_value:
            return field
        with contextlib.suppress(PlaywrightError, FillError):
            if await page.locator(field.key).first.evaluate(
                "(el, block) => !!el.closest(block)", _REGULATORY, timeout=_LOOK_MS
            ):
                await self.pace()
                if rows := await self._cx_rows(page, field):
                    self._rows[field.key] = rows
                    return field.model_copy(update={"options": rows})
        return field

    async def _pills(self, page: Page) -> list[FormField]:
        groups: list[dict[str, Any]] = await page.evaluate(
            _PILLS_JS, f"{_ESIGN}, {_NOT_FILLED}, {_SUB_FORM}, {_TITLE}"
        )
        return [
            FormField(
                key=g["key"],
                label=clean(g["label"]),
                kind="radio",
                required=g["required"],
                options=[clean(o) for o in g["options"]],
                option_keys=g["optionKeys"],
                current_value=clean(g["value"]) if g["value"] is not None else None,
            )
            for g in groups
        ]

    async def new_fields(self, page: Page, known: Collection[str]) -> list[FormField]:
        # Only there: elsewhere a box Oracle drew again under a new id would be filled twice.
        found = []
        for f in await self._read_again(page, known):
            with contextlib.suppress(PlaywrightError):
                if await page.locator(f.key).first.evaluate(
                    "(el, block) => !!el.closest(block)", _QUESTIONS, timeout=_LOOK_MS
                ):
                    found.append(f)
        return found

    async def _current(self, page: Page) -> dict[str, str | list[str] | None]:
        current = await super()._current(page)
        boxes = [
            FormField(key=k, label="", kind="checkbox", current_value=v) for k, v in current.items()
        ]
        groups = {
            f.key: f.current_value
            for f in await self._tick_groups(page, boxes)
            if f.key not in current
        }
        return current | groups | {f.key: f.current_value for f in await self._pills(page)}

    async def _choose(self, page: Page, field: FormField, option: str) -> None:
        await self.pace()
        await super()._choose(page, field, option)

    async def _left_alone(self, page: Page, field: FormField) -> bool:
        skip = _NOT_FILLED if field.required else f"{_NOT_FILLED}, {_LOCATION_PICKER}"
        with contextlib.suppress(PlaywrightError):
            return bool(
                await page.locator(field.key).first.evaluate(
                    "(el, skip) => !!el.closest(skip)", skip
                )
            )
        return False

    async def fill(
        self,
        page: Page,
        answers: Sequence[Answer],
        files: Documents,
        *,
        fields: Sequence[FormField] | None = None,
        exact: bool = False,
    ) -> FillReport:
        if fields is None:
            fields = await self.fields(page)
        by_key = {f.key: f for f in fields}
        sourced = {a.field_key: a for a in answers if a.field_key in self._sources}
        answers = [a for a in answers if a.field_key not in sourced]
        own: dict[str, tuple[FormField, Answer]] = {}
        rest: list[Answer] = []
        gone: list[FieldFill] = []
        for given in answers:
            field = by_key.get(given.field_key)
            answer = _with_scheme(field, given) if field else given
            # A copied answer was his for another form, not this signature.
            unsigned = given.source not in _SIGNED_BY or given.reused is not None
            if field and unsigned and await self._signature(page, field):
                gone.append(_failed(field, _shown(answer), ORACLE_ESIGN))
                continue
            role = await self._role(page, field) if field else None
            if field is None or role is None or (role == "phone" and role in own):
                rest.append(answer)
            elif role == _GONE:
                gone.append(_failed(field, _shown(answer), _GONE))
            elif role in (*_ADDRESS, _DIAL_CODE, "phone") and role not in own:
                own[role] = (field, answer)
            else:
                own[field.key] = (field, answer)
        answered = {a.field_key for a in answers}
        counties = [
            f
            for f in fields
            if f.key not in answered
            and f.kind == "combobox"
            and await self._role(page, f) == _COUNTY
        ]
        report = await super().fill(page, rest, files, fields=fields, exact=exact)
        filled = await self._fill_own(page, own, exact=exact)
        self._filled = True
        entries, self._entries_failed = self._entries_failed, []
        checked = await self._still_valid(page, report.fields + filled)
        for key, source in self._sources.items():
            done = await self._fill_source(page, source, by_key.get(key), sourced.get(key), exact)
            checked += [done] if done else []
        return FillReport(fields=checked + gone + await self._own_county(page, counties) + entries)

    async def _still_valid(self, page: Page, fills: list[FieldFill]) -> list[FieldFill]:
        """A box Oracle marked invalid holds what was typed, but Oracle won't take it."""
        # Oracle checks a box as it's left, and the last one filled still has the focus.
        with contextlib.suppress(PlaywrightError):
            await page.evaluate("() => document.activeElement?.blur()")
        keys = [f.field_key for f in fills if f.ok]
        marks: list[str | None] = [None] * len(keys)
        async for _ in until(_CHECK_S, every=0.1, wait_first=True):
            with contextlib.suppress(PlaywrightError):
                marks = await page.evaluate(_INVALID_JS, keys)
            if any(m is not None for m in marks):
                break
        said_for = dict(zip(keys, marks, strict=True))
        checked = []
        for item in fills:
            said = said_for.get(item.field_key) if item.ok else None
            if said is None:
                checked.append(item)
                continue
            error = f"{ORACLE_INVALID}: {clean(said)}" if clean(said) else ORACLE_INVALID
            checked.append(item.model_copy(update={"ok": False, "error": error}))
        return checked

    async def _own_county(self, page: Page, counties: list[FormField]) -> list[FieldFill]:
        """A County he has no answer for that Oracle filled from the ZIP (with the first of
        its counties) fails the fill, so it stops for him even where County isn't required:
        the fields a prepare decides on were read before Oracle filled it."""
        found = []
        for county in counties:
            with contextlib.suppress(PlaywrightError):
                shown = await page.locator(county.key).first.input_value(timeout=_LOOK_MS)
                if shown.strip():
                    found.append(_failed(county, "", ORACLE_OWN_COUNTY, shown))
        return found

    async def _signature(self, page: Page, field: FormField) -> bool:
        with contextlib.suppress(PlaywrightError):
            return bool(
                await page.locator(field.key).first.evaluate(
                    "(el, esign) => !!el.closest(esign)", _ESIGN, timeout=_LOOK_MS
                )
            )
        return False

    async def _attach(self, page: Page, field: FormField, path: Path) -> str:
        box = page.locator(field.key).first
        slot: str | None = await box.evaluate(_SLOT_JS, timeout=_LOOK_MS)
        if slot is not None:
            self._slots[field.key] = slot
        await box.set_input_files(path)
        if slot is not None:
            named = page.locator(f"{slot} >> {_UPLOADED}").filter(has_text=path.name)
            await appears(named, self.page_timeout_ms)
        return path.name

    async def _upload_name(self, page: Page, field: FormField) -> Locator | None:
        slot = self._slots.get(field.key)
        return page.locator(f"{slot} >> {_UPLOADED}") if slot else None

    async def upload_shown(self, page: Page, field: FormField, filename: str) -> bool:
        # Only Oracle naming the file says it has it: the box can hold a file it refused.
        shown = await self._upload_name(page, field)
        if shown is None or not await shown.count():
            return False
        return filename in clean(await shown.first.inner_text())

    async def _role(self, page: Page, field: FormField) -> str | None:
        """The phone box, a cx-select's name, or None for a box the generic fill takes."""
        try:
            role: str | None = await page.locator(field.key).first.evaluate(
                _CONTROL_JS, [_CX_SELECT, _PHONE], timeout=_LOOK_MS
            )
        except PlaywrightError:
            return _GONE
        return role

    async def _fill_own(
        self, page: Page, own: dict[str, tuple[FormField, Answer]], *, exact: bool
    ) -> list[FieldFill]:
        done: list[_Own] = []

        async def attempt(role: str, fill: Callable[[FormField, Answer], Awaitable[_Own]]) -> None:
            if role not in own:
                return
            field, answer = own.pop(role)
            try:
                done.append(await fill(field, answer))
            except (FillError, PlaywrightError) as exc:
                done.append(_Own(field, _shown(answer), lambda _: False, str(exc).splitlines()[0]))
            await self.pace()

        state = own[_STATE][0].key if _STATE in own else None

        def names(answer: Answer) -> list[str]:
            if isinstance(answer.value, FileRef):
                raise FillError("an Oracle list can't take a document")
            value = first_choice(answer.value)
            # Oracle's suggestions spell the state out ("VIRGINIA"); its State box may not.
            spelled = US_STATES.get(value.strip().upper()) if answer.field_key == state else None
            return [value, *([spelled] if spelled else []), *([] if exact else answer.aliases)]

        # Kept for the boxes below them, as each is taken out of `own` once tried.
        places = {role: own[role][1] for role in (_CITY, _COUNTY, _STATE) if role in own}

        async def pick(
            field: FormField, answer: Answer, *, typing: bool = True, role: str = ""
        ) -> _Own:
            wanted = names(answer)
            if answer.only_among or answer.sole_row:
                rows = await self._cx_rows(page, field)
                if answer.sole_row:
                    wanted = [check_sole_row(rows, answer.only_among)]
                else:
                    check_only_among(rows, answer.only_among)
            above = _ABOVE.get(role)
            place = (
                None
                if above is None
                else [_as_place(r, names(places[r])) if r in places else None for r in above]
            )
            taken = await self._cx_pick(page, field, wanted, typing=typing, place=place)
            return _Own(
                field,
                taken,
                lambda shown: (
                    _is(shown, wanted) or (place is not None and _is(_head(shown), wanted))
                ),
            )

        async def county(field: FormField, answer: Answer) -> _Own:
            # Typing over County clears it, and Oracle then empties the ZIP and City.
            return await pick(field, answer, typing=False, role=_COUNTY)

        async def dial_code(field: FormField, answer: Answer) -> _Own:
            wanted = names(answer)
            shown = await page.locator(field.key).first.input_value()
            if shown.strip() == "+1" and any(norm(n) in _US for n in wanted):
                return _Own(field, shown, lambda now: now.strip() == "+1")
            return await pick(field, answer)

        async def phone(field: FormField, answer: Answer) -> _Own:
            return await self._type_phone(page, field, names(answer)[0])

        async def line_one(field: FormField, answer: Answer) -> _Own:
            street = names(answer)[0]
            await self._address_line(page, field, street, own, names)
            return _Own(field, street, lambda shown: _is(shown, [street]))

        address = any(role in own for role in _ADDRESS)
        await attempt(_DIAL_CODE, dial_code)
        await attempt("phone", phone)
        await attempt("country", pick)
        await attempt("addressLine1", line_one)
        # What the suggestion didn't set right is picked box by box, once Oracle's lookups
        # for it are done. County comes last, as a ZIP picked after it would put back Oracle's
        # first county for that ZIP.
        await attempt(_ZIP, functools.partial(pick, role=_ZIP))
        if address:
            await self._address_settled(page)
        for role in (_CITY, _STATE, *[r for r in own if r != _COUNTY]):
            await attempt(role, functools.partial(pick, role=role))
        if address:
            await self._address_settled(page)
        await attempt(_COUNTY, county)

        return [await self._read_own(page, item) for item in done]

    async def _read_own(self, page: Page, item: _Own) -> FieldFill:
        try:
            actual: str | None = await page.locator(item.field.key).first.input_value(
                timeout=_LOOK_MS
            )
        except PlaywrightError:
            actual = None
        error = item.error
        if error is None and actual is None:
            error = _GONE
        elif error is None and not item.accepts(actual or ""):
            error = f"shows {actual!r}"
        return FieldFill(
            field_key=item.field.key,
            label=item.field.label,
            kind=item.field.kind,
            expected=item.expected,
            actual=actual,
            ok=error is None,
            error=error,
        )

    async def _address_settled(self, page: Page) -> None:
        """Waits for Oracle's address lookups to finish: the ZIP comes at once, City, State and
        County from later lookups that would overwrite a pick made before them."""
        boxes = page.locator(", ".join(f"input[name={n}]" for n in (_ZIP, _CITY, _STATE, _COUNTY)))
        before: list[str] | None = None
        steady = 0.0
        async for _ in until(self.settle_ms / 1000, every=0.1):
            with contextlib.suppress(PlaywrightError):
                now = await boxes.evaluate_all("(els) => els.map((el) => el.value)")
                steady = steady + 0.1 if now == before else 0.0
                before = now
                if all(v.strip() for v in now) and steady >= _STEADY_S:
                    return

    async def _type_phone(self, page: Page, field: FormField, number: str) -> _Own:
        digits = re.sub(r"\D", "", number)
        if len(digits) == 11 and digits.startswith("1"):
            # The country code has its own box.
            digits = digits[1:]
        box = page.locator(field.key).first
        if re.sub(r"\D", "", await box.input_value()) != digits:
            await box.click()
            await box.select_text()
            await box.press_sequentially(digits, delay=_TYPING_MS)
        return _Own(field, digits, lambda shown: re.sub(r"\D", "", shown) == digits)

    async def _address_line(
        self,
        page: Page,
        field: FormField,
        street: str,
        own: dict[str, tuple[FormField, Answer]],
        names: Callable[[Answer], list[str]],
    ) -> None:
        """Types line 1 and picks Oracle's suggestion that is his street with his ZIP, city
        and state, which fills those boxes (and a county) for him. Without one, the typed line
        stays and the boxes are picked one by one."""
        box = page.locator(field.key).first
        if _is(await box.input_value(), [street]):
            return
        await box.click()
        await box.select_text()
        await box.press_sequentially(street, delay=_TYPING_MS)
        place = {role: names(own[role][1]) for role in (_ZIP, _CITY, _STATE) if role in own}
        if len(place) < 3:
            await box.press("Escape")
            return
        zip_code = place[_ZIP][0]
        listbox = await self._listbox(page, box)
        row = await self._find_row(
            listbox, lambda text: _carries(text, street, zip_code, place[_CITY], place[_STATE])
        )
        if row is None:
            await box.press("Escape")
            return
        await self.pace()
        await self._click_row(listbox, row, field)

    async def _listbox(self, page: Page, control: Locator) -> Locator:
        grid = await control.get_attribute("aria-controls") or ""
        return page.locator(f'[id="{grid}"]')

    async def _cx_open(self, page: Page, control: Locator) -> Locator:
        toggle = page.locator(f'[id="{await control.get_attribute("id")}-toggle-button"]')
        await (toggle.first if await toggle.count() else control).click()
        return await self._listbox(page, control)

    async def _cx_rows(self, page: Page, field: FormField) -> list[str]:
        """Every row the list offers unfiltered, for an answer that may only be one of them."""
        control = page.locator(field.key).first
        listbox = await self._cx_open(page, control)
        rows = await self._settled_rows(listbox, self.settle_ms)
        await control.press("Escape")
        return rows

    async def _cx_pick(
        self,
        page: Page,
        field: FormField,
        names: list[str],
        *,
        typing: bool = True,
        place: Sequence[Sequence[str] | None] | None = None,
    ) -> str:
        """Picks the row that is the answer word for word, typing it to filter a long list
        where `typing` allows. A near row is never taken: without the answer, the list is
        closed with Escape. With `place` (his answers for the places above an address box), a
        row naming the answer and where it lies is taken when it's the only one that fits."""
        control = page.locator(field.key).first
        shown = await control.input_value(timeout=_LOOK_MS)
        if _is(shown, names):
            return shown
        listbox = await self._cx_open(page, control)
        # A long list may draw no rows until something is typed, so it isn't waited on long.
        wait_ms = self.settle_ms if not typing else min(self.settle_ms, _LOOK_MS)
        rows = await self._settled_rows(listbox, wait_ms)
        if typing and not any(_is(r, names) for r in rows):
            await control.select_text()
            await control.press_sequentially(names[0], delay=_TYPING_MS)
            found = await self._find_row(
                listbox,
                lambda text: _is(text, names) or (place is not None and _is(_head(text), names)),
            )
            if found is None or _is(found, names):
                rows = [found] if found else []
            else:
                # Every place the answer lies in comes with the one lookup, and all count.
                rows = await self._settled_rows(listbox, self.settle_ms)
        row = next((r for r in rows if _is(r, names)), None)
        try:
            if row is None and place is not None:
                row = _placed(field.label, names, rows, place)
            if row is None:
                raise FillError(f"{field.label}: Oracle's list has no {names[0]!r}")
        except FillError:
            await control.press("Escape")
            raise
        await self.pace()
        await self._click_row(listbox, row, field)
        took = row if _is(row, names) else _head(row)
        async for _ in until(self.settle_ms / 1000):
            if _is(await control.input_value(timeout=_LOOK_MS), [row, took]):
                return took
        raise FillError(f"{field.label}: Oracle didn't take {row!r}")

    async def _read_rows(self, listbox: Locator) -> tuple[bool, list[str]]:
        seen: dict[str, Any] | None = await listbox.evaluate_all(_ROWS_JS, _ROWS)
        if seen is None:
            return True, []
        return bool(seen["busy"]), [r for r in map(clean, seen["rows"]) if r]

    async def _settled_rows(self, listbox: Locator, wait_ms: float) -> list[str]:
        """The rows once the list has loaded and stopped changing, or what it shows when the
        time is up."""
        before: list[str] | None = None
        steady = 0.0
        async for _ in until(wait_ms / 1000, every=0.1):
            with contextlib.suppress(PlaywrightError):
                busy, rows = await self._read_rows(listbox)
                steady = steady + 0.1 if rows == before else 0.0
                before = rows
                if rows and not busy and steady >= _STEADY_S:
                    return rows
        return before or []

    async def _find_row(self, listbox: Locator, wanted: Callable[[str], bool]) -> str | None:
        """The first row the list shows that is wanted, looking again while it fills."""
        async for _ in until(self.settle_ms / 1000):
            with contextlib.suppress(PlaywrightError):
                _, rows = await self._read_rows(listbox)
                if row := next((r for r in rows if wanted(r)), None):
                    return row
        return None

    async def _click_row(self, listbox: Locator, row: str, field: FormField) -> None:
        # Found again by its text right before the click: the list may have filtered again
        # since, and the same place can hold another row.
        _, rows = await self._read_rows(listbox)
        if row not in rows:
            raise FillError(f"{field.label}: Oracle's list no longer shows {row!r}")
        await listbox.locator(_ROWS).nth(rows.index(row)).click()

    def use_resume(self, jobs: Sequence[Job], schools: Sequence[School]) -> None:
        self._jobs, self._schools = tuple(jobs), tuple(schools)

    async def add_entries(self, page: Page, wanted: Mapping[str, int]) -> list[str]:
        """On the Experience step: each resume job and school, through its Add sub-form. What
        can't be added is cancelled and fails the fill. On the last step: opens Source Name's
        sub-form for the fill to answer."""
        if await self._gate_shown(page):
            return []
        # A block drawn late would have no Add tile yet, and its entries no failure to show.
        await self._wait_drawn(page)
        jobs = [
            _Entry(
                f"Experience: {job.org}",
                job.org,
                _job_card(job),
                functools.partial(self._fill_job, page, job=job),
            )
            for job in self._jobs
        ]
        schools = [
            _Entry(
                f"Education: {school.name}",
                school.name,
                _school_card(school),
                functools.partial(self._fill_school, page, school=school),
            )
            for school in self._schools
        ]
        await self._add_all(page, "experience", "129", jobs)
        await self._add_all(page, "education", "106", schools)
        sources = await self._find_sources(page)
        self._sources = {s.key: s for s in sources}
        for source in sources:
            await self._open_source(page, source)
        return []

    async def _find_sources(self, page: Page) -> list[_Source]:
        blocks: list[list[str]] = await page.evaluate(_BLOCKS_JS)
        return [
            _Source(label, f'[id="{block}"]')
            for block, title in blocks
            if (label := clean(title).rstrip(" *"))
            and (
                "source" in norm(label).split()
                or asks_where_found(FormField(key="", label=label, kind="text"))
            )
        ]

    async def _with_sources(self, page: Page, fields: list[FormField]) -> list[FormField]:
        """Each where-found block as one field under its list's own key, whatever its sub-form
        holds: a saved card shows as the list's pick, and a closed block is still asked."""
        sources = await self._find_sources(page)
        self._sources = {s.key: s for s in sources}
        if not sources:
            return fields
        where: list[int] = await page.evaluate(
            _IN_FORM_JS, [[f.key for f in fields], [s.form for s in sources]]
        )
        kept = [f for f, i in zip(fields, where, strict=True) if i < 0]
        for n, source in enumerate(sources):
            section = next((f.section for f, i in zip(fields, where, strict=True) if i == n), None)
            kept.append(await self._source_field(page, source, section))
        return kept

    async def _source_field(self, page: Page, source: _Source, section: str | None) -> FormField:
        # Optional: Oracle doesn't require the block, only the list once its form is open, and
        # a source he saves himself after a failure must not read as unanswered.
        field = FormField(
            key=source.key, label=source.label, kind="combobox", required=False, section=section
        )
        box = page.locator(source.key)
        if await page.locator(source.form).count():
            if not await box.count():
                return field
            rows = self._rows.get(source.key)
            if rows is None:
                with contextlib.suppress(PlaywrightError, FillError):
                    await self.pace()
                    rows = self._rows[source.key] = await self._cx_rows(page, field)
            shown = None
            with contextlib.suppress(PlaywrightError):
                shown = await box.first.input_value(timeout=_LOOK_MS)
            return field.model_copy(update={"options": rows or [], "current_value": shown or None})
        saved: list[list[str]] = await page.locator(f"{source.block} {_SAVED_CARD}").evaluate_all(
            _CARD_LINES_JS
        )
        if saved and saved[0]:
            return field.model_copy(update={"current_value": [saved[0][0]]})
        return field

    async def _open_source(self, page: Page, source: _Source) -> bool:
        """Opens the block's Add form unless it is open or holds a card; whether it's open."""
        block = page.locator(source.block)
        form = page.locator(source.form)
        if await form.count():
            return True
        if await block.locator(f"{_SAVED_CARD}, {_DRAFT_CARD}").count():
            return False
        with contextlib.suppress(PlaywrightError):
            await self.pace()
            await block.locator(f"{_ADD_ANY}:visible").first.click(timeout=_LOOK_MS)
            # Drawn late, it's still used: the fill saves or cancels whatever is open.
            return await appears(form, self.settle_ms * 2)
        return False

    async def _fill_source(
        self,
        page: Page,
        source: _Source,
        field: FormField | None,
        answer: Answer | None,
        exact: bool,
    ) -> FieldFill | None:
        """Picks and saves the where-found answer, or compares it with a saved card. A form
        that can't be saved is cancelled, never left open or given a pick Teky can't vouch for.
        A block left out of this fill only has its open form cancelled."""
        block = page.locator(source.block)
        form = page.locator(source.form)
        cards = block.locator(_SAVED_CARD)
        expected = _shown(answer) if answer else ""
        if field is None:
            if not await form.count():
                return None
            field = FormField(key=source.key, label=source.label, kind="combobox")
            error = "Teky didn't get to it; add it in your own browser"
        elif await block.locator(_DRAFT_CARD).count():
            error = "Oracle lists an unfinished one from before; finish it in your own browser"
        elif not await form.count() and await cards.count():
            return await self._card_matches(field, answer, cards)
        elif answer is None:
            error = "Teky has no answer for it; add it in your own browser"
        elif not _sure(answer):
            error = (
                "Teky saves only your saved answer or its rule here; pick it in your own browser"
            )
        else:
            try:
                return await self._save_source(page, source, field, answer, exact)
            except (FillError, PlaywrightError) as exc:
                error = str(exc).splitlines()[0]
                if not isinstance(exc, _NotSeen):
                    error = f"{error}; add it in your own browser"
        await self._cancel(page, block, source.form)
        return _failed(field, expected, error)

    async def _card_matches(
        self, field: FormField, answer: Answer | None, cards: Locator
    ) -> FieldFill | None:
        # A guess Teky refused to save never outranks a card he saved himself.
        if not _sure(answer):
            return None
        assert answer is not None
        expected = _shown(answer)
        lines = [line for card in await cards.evaluate_all(_CARD_LINES_JS) for line in card]
        if not any(_is(line, [expected]) for line in lines):
            error = (
                "Oracle already has another source saved and Teky never replaces it; "
                "change it in your own browser if you want this one"
            )
            return _failed(field, expected, error, ", ".join(lines))
        return FieldFill(
            field_key=field.key, label=field.label, kind=field.kind,
            expected=expected, actual=expected, ok=True,
        )  # fmt: skip

    async def _save_source(
        self, page: Page, source: _Source, field: FormField, answer: Answer, exact: bool
    ) -> FieldFill:
        if isinstance(answer.value, FileRef):
            raise FillError("an Oracle list can't take a document")
        block = page.locator(source.block)
        cards = block.locator(_SAVED_CARD)
        if not await self._open_source(page, source):
            raise FillError("Oracle didn't open its form")
        before = await cards.count()
        names = [first_choice(answer.value), *([] if exact else answer.aliases)]
        taken = await self._cx_pick(page, field, names)
        await self.pace()
        await block.locator(_SAVE).first.click()
        await self._saved(page, source.form, cards, before)
        return FieldFill(
            field_key=field.key, label=field.label, kind=field.kind,
            expected=taken, actual=taken, ok=True,
        )  # fmt: skip

    async def _add_all(self, page: Page, kind: str, content: str, entries: list[_Entry]) -> None:
        tile = _ADD.format(content)
        if not entries:
            return
        # Not found by its tile: Oracle hides the tile while the sub-form is open, and Save and
        # Cancel are clicked then.
        block = page.locator(f"{_ITEMS}:visible", has=page.locator(tile)).first
        form = f"{_ITEMS}:has({tile}) {_SUB_FORM}"
        if await block.locator(_SUB_FORM).count():
            # Opened by Oracle itself or left by an earlier fill: nothing in it is his entry.
            await self._cancel(page, block, form)
            if await page.locator(form).count():
                for n, entry in enumerate(entries, 1):
                    self._entry_failed(
                        entry,
                        f"{tile}:entry-{n}",
                        f"Oracle has an unfinished {kind} form open that wouldn't cancel; "
                        f"add {entry.name} in your own browser",
                    )
                return
        if not await page.locator(f"{tile}:visible").count():
            return
        cards = block.locator(_CARD.format(content))
        unmatched: list[list[str] | None] = await cards.evaluate_all(_VALID_CARD_LINES_JS)
        earlier = len(unmatched)
        for n, entry in enumerate(entries, 1):
            key = f"{tile}:entry-{n}"
            if not earlier:
                await self._add_entry(page, block, tile, cards, entry=entry, key=key)
                continue
            # A draft from an earlier visit: each card stands for one entry at most, and one no
            # card shows isn't added, as the card may only not show it.
            hit = next(
                (i for i, lines in enumerate(unmatched) if lines and entry.shown_by(lines)), None
            )
            if hit is not None:
                unmatched.pop(hit)
                continue
            self._entry_failed(
                entry,
                key,
                f"Oracle already lists {earlier} {kind} entries from an earlier visit; "
                f"check that {entry.name} is among them",
            )

    def _entry_failed(self, entry: _Entry, key: str, error: str) -> None:
        field = FormField(key=key, label=entry.label, kind="text")
        self._entries_failed.append(_failed(field, entry.name, error))

    async def _add_entry(
        self, page: Page, block: Locator, tile: str, cards: Locator, *, entry: _Entry, key: str
    ) -> None:
        form = f"{_ITEMS}:has({tile}) {_SUB_FORM}"
        try:
            before = await cards.count()
            await self.pace()
            await page.locator(f"{tile}:visible").first.click()
            if not await appears(page.locator(form), self.settle_ms):
                raise FillError("Oracle didn't open its form")
            await entry.fill(form)
            await self.pace()
            await block.locator(_SAVE).first.click()
            await self._saved(page, form, cards, before)
        except (FillError, PlaywrightError) as exc:
            error = str(exc).splitlines()[0]
            if not isinstance(exc, _NotSeen):
                error = f"{error}; add it in your own browser"
            self._entry_failed(entry, key, error)
            await self._cancel(page, block, form)

    async def _saved(self, page: Page, form: str, cards: Locator, before: int) -> None:
        # Told by the cards alone: what a saved card says isn't known well enough to read.
        async for _ in until(self.settle_ms / 1000):
            if not await page.locator(form).count() and await cards.count() == before + 1:
                return
        if await page.locator(form).count():
            raise FillError("Oracle kept its form open after Add")
        raise _NotSeen(
            "Oracle closed its form but shows no new saved entry; "
            "check whether Oracle saved it in your own browser"
        )

    async def _cancel(self, page: Page, block: Locator, form: str) -> None:
        # A half-filled sub-form is never left open: Oracle's autosave would keep it.
        with contextlib.suppress(PlaywrightError):
            if await page.locator(form).count():
                await self.pace()
                await block.locator(_CANCEL).first.click()
                await page.locator(form).first.wait_for(state="detached", timeout=self.settle_ms)

    async def _fill_job(self, page: Page, form: str, job: Job) -> None:
        await self._type(page, f"{form} input[name=employerName]", job.org)
        await self._type(page, f"{form} input[name=jobTitle]", job.role)
        if job.start:
            await self._month_year(page, form, "startDate", "Start Date", job.start)
        if job.current:
            await self._tick(
                page, f"{form} [id^=af-checkbox-currentJobFlag-]", "Current Job", on=True
            )
        elif job.end:
            await self._month_year(page, form, "endDate", "End Date", job.end)

    async def _fill_school(self, page: Page, form: str, school: School) -> None:
        names = [school.name, *school.other_names]
        await self._search_pick(
            page,
            FormField(
                key=f"{form} input[name=educationalEstablishment]", label="School", kind="combobox"
            ),
            names,
            lambda rows: school_option(rows, names),
        )
        spellings = degree_aliases(school.degree)
        # The list shows nothing until typed into; a level's first word finds its rows.
        stem = re.match(r"[A-Za-z]+", spellings[0]) if spellings else None
        await self._search_pick(
            page,
            FormField(key=f"{form} input[name=contentItemId]", label="Degree", kind="combobox"),
            [stem[0] if stem else school.degree],
            lambda rows: (
                degree_option(rows, school.degree)
                or equal_option(rows, [school.degree, *spellings])
            ),
        )
        if school.major:
            await self._type(page, f"{form} input[name=major]", school.major)
        pills = page.locator(f"{form} [data-qa=educationLevel] button[role=radio]")
        levels = [clean(t) for t in await pills.all_text_contents()]
        if (level := degree_option(levels, school.degree)) is not None:
            pill = pills.nth(levels.index(level))
            if await pill.get_attribute("aria-checked") != "true":
                await self.pace()
                await pill.click()
        # Ticked only once the resume's graduation month is past; one ahead isn't graduated.
        graduated = school.end is not None and month_index(school.end) < month_index(date.today())
        await self._tick(
            page, f"{form} [id^=af-checkbox-graduatedFlag-]", "Graduated", on=graduated
        )

    async def _type(self, page: Page, selector: str, text: str) -> None:
        box = page.locator(selector).first
        if (await box.input_value(timeout=_LOOK_MS)).strip() == text.strip():
            return
        await self.pace()
        await box.click()
        await box.select_text()
        await box.press_sequentially(text, delay=_TYPING_MS)

    async def _tick(self, page: Page, selector: str, label: str, *, on: bool) -> None:
        box = page.locator(selector).first
        if await box.is_checked(timeout=_LOOK_MS) == on:
            return
        await self.pace()
        await page.locator(_TICK.format(await box.get_attribute("id"))).first.click()
        if await box.is_checked() != on:
            raise FillError(f"Oracle didn't take the {label} tick")

    async def _month_year(self, page: Page, form: str, name: str, label: str, when: date) -> None:
        for part, names in (("month", _month_names(when)), ("year", [str(when.year)])):
            box = FormField(
                key=f"{form} [id^={part}-{name}-]", label=f"{label} {part}", kind="combobox"
            )
            await self._cx_pick(page, box, names)
            await self.pace()

    async def _search_pick(
        self,
        page: Page,
        field: FormField,
        typed: Sequence[str],
        choose: Callable[[list[str]], str | None],
    ) -> str:
        """Types each spelling into a list that draws rows only for what's typed, and picks the
        row `choose` takes from them; never a near one."""
        control = page.locator(field.key).first
        listbox = await self._listbox(page, control)
        for text in typed:
            await self.pace()
            await control.click()
            await control.select_text()
            await control.press_sequentially(text, delay=_TYPING_MS)
            row = choose(await self._settled_rows(listbox, self.settle_ms))
            if row is None:
                continue
            await self.pace()
            await self._click_row(listbox, row, field)
            async for _ in until(self.settle_ms / 1000):
                if _is(await control.input_value(timeout=_LOOK_MS), [row]):
                    return row
            raise FillError(f"Oracle's {field.label} list didn't take {row!r}")
        await control.press("Escape")
        raise FillError(f"Oracle's {field.label} list has no {typed[0]!r}")

    async def detect_blockers(self, page: Page) -> list[str]:
        if self._problem == ORACLE_INTERNAL:
            # The employee sign-in is no form for Teky, and may still be passing the window on.
            return [ORACLE_INTERNAL]
        if not await self._gate_shown(page):
            blockers = await super().detect_blockers(page)
            if self._undrawn:
                blockers.append(ORACLE_UNDRAWN)
            return blockers + await self._unfinished(page) if self._filled else blockers
        common = await self._common_blockers(page, await read_signals(page))
        if self._problem is not None:
            return [*common, self._problem]
        if self.email and await page.locator(_PIN).count():
            # A new code is asked for only after Gmail was read and had none.
            looked = ""
            if self._resent and self._turned_down:
                looked = ", but didn't take the new one Teky asked for and read from Gmail"
            elif self._resent:
                looked = (
                    ", but none Teky could use reached Gmail, even after it asked Oracle for a "
                    "new one"
                )
            return [
                *common,
                f"{ORACLE_CODE} {self.email}{looked}; finish this one in your own browser",
            ]
        # The gate may be drawn after the URL changes, so the URL alone settles it.
        return [*common, ORACLE_EMAIL_GATE]

    async def _unfinished(self, page: Page) -> list[str]:
        found = []
        # Every section is in the page; only the one shown counts.
        unsigned = page.locator(f"{_ESIGN} input:visible")
        if any(
            not v.strip() for v in await unsigned.evaluate_all("(els) => els.map((e) => e.value)")
        ):
            found.append(ORACLE_ESIGN)
        labels: list[str] = await page.evaluate(
            _UNFINISHED_JS, [f"{_ESIGN}, {_NOT_FILLED}", _NOT_FILLED, self.submit_selector]
        )
        if labels:
            names = ", ".join(clean(label).rstrip(" *") for label in labels)
            found.append(f"{ORACLE_UNFINISHED}: {names}; finish them in your own browser")
        return found

    async def next_step(self, page: Page) -> bool:
        button = page.locator("[data-qa=applyFlowPaginationNextButton]")
        if not await button.count():
            return False
        self._filled = False
        self._undrawn = False
        self._section_read = False
        before = (_section(page.url), await self._step_header(page))
        await self.pace()
        await button.first.click()

        async def moved() -> bool:
            # The address changes before the new section is drawn; its header says it is.
            if _section(page.url) in (None, before[0]):
                return False
            header = await self._step_header(page)
            return not header or header != before[1]

        async def errors() -> list[str]:
            return [
                e for t in await page.locator(_ERROR_TOAST).all_inner_texts() if (e := clean(t))
            ]

        # Oracle's Next never checks the fields, so only a toast keeps the page.
        await moved_on(
            page,
            moved,
            errors,
            timeout_ms=self.page_timeout_ms,
            settle_ms=self.settle_ms,
            kept="Oracle kept the page",
            stuck="Oracle didn't move on to the next section",
        )
        return True

    async def _step_header(self, page: Page) -> str:
        # "<job> application, step 2 of 4", in a header only screen readers see.
        return " ".join(map(clean, await page.locator(_STEP_HEADER).all_text_contents()))

    async def _gate_shown(self, page: Page) -> bool:
        return bool(_GATE_PATH.search(urlsplit(page.url).path)) or bool(
            await page.locator(_GATE).count()
        )
