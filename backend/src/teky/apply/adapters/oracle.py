import contextlib
import re
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, ClassVar
from urllib.parse import urlsplit

from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Locator, Page, Response

from teky.apply.adapters.base import EmailCheck, FieldFill, FillError, FillReport, host
from teky.apply.adapters.choices import first_choice
from teky.apply.adapters.generic import GenericAdapter, check_only_among, check_sole_row
from teky.apply.adapters.waiting import appears, moved_on, until
from teky.apply.answers import US_STATES
from teky.apply.browser import untraced
from teky.apply.escalation import read_signals
from teky.apply.form import FormField, clean, extract_fields
from teky.apply.sheet import Answer, Documents, FileRef, norm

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
ORACLE_CAPTCHA = "Oracle's email page wants a CAPTCHA solved; finish this one in your own browser"
# Followed by the error Oracle showed.
ORACLE_ESIGN = "Oracle wants your e-signature on the last step; sign it in your own browser"
# Followed by the labels still empty.
ORACLE_UNFINISHED = "Oracle's form still has required fields empty"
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
_ERROR_TOAST = "li.cx-notifications__item--error"
_TOKENS = "/recruitingCEVerificationTokens"
_SECTION = re.compile(r"/apply/section/(\d+)")
_STEP_HEADER = "h1"
# Every section has one of these once it is drawn; the address changes before that.
_PAGINATION = "[data-qa=applyFlowPaginationNextButton], button.apply-flow-pagination__submit-button"
# Signing is his to do (commit 4 types it once he approves); until then it is never read.
_ESIGN = ".esign-form"
# Labels of the shown required boxes still empty, and of rows Oracle marked invalid. Oracle
# draws each label as "labelText-<control id>".
_UNFINISHED_JS = """(esign) => {
  const label = (el) => {
    const id = el.id || el.querySelector("[id]")?.id || "";
    const text = document.getElementById("labelText-" + id) || el.closest(".input-row")
      ?.querySelector("[id^=labelText-], label");
    return (text?.textContent || el.getAttribute("aria-label") || el.name || "").trim();
  };
  const empty = [...document.querySelectorAll(
      "input[required], input[aria-required=true], select[required], textarea[required], "
      + "textarea[aria-required=true]")]
    .filter((el) => !["hidden", "file", "checkbox", "radio"].includes(el.type))
    .filter((el) => !el.closest(esign) && el.offsetParent && !el.value.trim());
  const invalid = [...document.querySelectorAll(".input-row--invalid")]
    .filter((row) => !row.closest(esign) && row.offsetParent);
  return [...new Set([...empty, ...invalid].map(label).filter(Boolean))];
}"""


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
_CONTROL_JS = """(el, [cx, phone]) => el.matches(phone) ? "phone"
  : el.matches(cx) ? (el.name || "cx") : null"""
# The address boxes Oracle fills from the line-1 suggestion, in the order they're checked.
_ZIP, _CITY, _STATE, _COUNTY = "postalCode", "city", "region2", "region1"
_ADDRESS = ("addressLine1", "country", _ZIP, _CITY, _STATE, _COUNTY)
_DIAL_CODE = "phoneNumber"
_US = {norm(n) for n in ("United States", "United States of America", "USA", "US")}
_GONE = "the box isn't on the page any more"
ORACLE_OWN_COUNTY = "Oracle filled County itself from the ZIP; pick your county"
# A box that should be there answers at once; never Playwright's 30 s.
_LOOK_MS = 2000
# A list or the address boxes count as settled once unchanged this long.
_STEADY_S = 0.5
_ROWS_JS = """(grids, rows) => grids.length ? {
  busy: grids[0].getAttribute("aria-busy") === "true",
  rows: [...grids[0].querySelectorAll(rows)].map((r) => r.textContent),
} : null"""


def _section(url: str) -> str | None:
    match = _SECTION.search(urlsplit(url).path)
    return match.group(1) if match else None


def _is(text: str, names: Sequence[str]) -> bool:
    return bool(norm(text)) and norm(text) in {norm(n) for n in names}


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


def _shown(answer: Answer) -> str:
    value = answer.value
    if isinstance(value, FileRef):
        return value.path.name
    return value if isinstance(value, str) else ", ".join(value)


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
    # Whether this section has been filled since it was reached: Next never checks anything,
    # so what a filled section still lacks is reported then, and not on arrival.
    _filled: bool = field(default=False, init=False, repr=False)

    @classmethod
    def matches(cls, url: str) -> bool:
        return host(url).endswith(".oraclecloud.com") and _PATH in urlsplit(url).path

    async def open(self, page: Page, url: str) -> None:
        self._problem = None
        self._waiting = None
        self._filled = False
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
                if await page.locator(_PIN).count():
                    self._waiting = EmailCheck(tenant=host(page.url), since=clicked_at)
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
            return False
        return True

    async def _captcha(self, page: Page) -> bool:
        return bool(await page.locator(_CAPTCHA).count() or (await read_signals(page)).captcha)

    async def email_check(self, page: Page) -> EmailCheck | None:
        if self._waiting is None or not await page.locator(_PIN).count():
            return None
        return self._waiting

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
        raise FillError("Oracle didn't take the emailed code")

    async def fields(self, page: Page) -> list[FormField]:
        if await self._gate_shown(page):
            return []
        # Oracle's lists are grids of rows the generic probe can't read, so it only spent
        # seconds on each; and an address list's rows depend on the boxes above it.
        fields = await extract_fields(page, probe=False)
        return [f for f in fields if not await self._left_alone(page, f)]

    async def _left_alone(self, page: Page, field: FormField) -> bool:
        with contextlib.suppress(PlaywrightError):
            return bool(
                await page.locator(field.key).first.evaluate(
                    "(el, skip) => !!el.closest(skip)", f"{_ESIGN}, {_NOT_FILLED}"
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
        own: dict[str, tuple[FormField, Answer]] = {}
        rest: list[Answer] = []
        gone: list[FieldFill] = []
        for answer in answers:
            field = by_key.get(answer.field_key)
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
        return FillReport(
            fields=report.fields + filled + gone + await self._own_county(page, counties)
        )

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
            aliases = [] if exact else answer.aliases
            return [value, *([spelled] if spelled else []), *aliases]

        async def pick(field: FormField, answer: Answer, *, typing: bool = True) -> _Own:
            wanted = names(answer)
            if answer.only_among or answer.sole_row:
                rows = await self._cx_rows(page, field)
                if answer.sole_row:
                    wanted = [check_sole_row(rows, answer.only_among)]
                else:
                    check_only_among(rows, answer.only_among)
            taken = await self._cx_pick(page, field, wanted, typing=typing)
            return _Own(field, taken, lambda shown: _is(shown, wanted))

        async def county(field: FormField, answer: Answer) -> _Own:
            # Typing over County clears it, and Oracle then empties the ZIP and City.
            return await pick(field, answer, typing=False)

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
        await attempt(_ZIP, pick)
        if address:
            await self._address_settled(page)
        for role in (_CITY, _STATE, *[r for r in own if r != _COUNTY]):
            await attempt(role, pick)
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
        self, page: Page, field: FormField, names: list[str], *, typing: bool = True
    ) -> str:
        """Picks the row that is the answer word for word, typing it to filter a long list
        where `typing` allows. A near row is never taken: without the answer, the list is
        closed with Escape."""
        control = page.locator(field.key).first
        shown = await control.input_value(timeout=_LOOK_MS)
        if _is(shown, names):
            return shown
        listbox = await self._cx_open(page, control)
        # A long list may draw no rows until something is typed, so it isn't waited on long.
        wait_ms = self.settle_ms if not typing else min(self.settle_ms, _LOOK_MS)
        rows = await self._settled_rows(listbox, wait_ms)
        row = next((r for r in rows if _is(r, names)), None)
        if row is None and typing:
            await control.select_text()
            await control.press_sequentially(names[0], delay=_TYPING_MS)
            row = await self._find_row(listbox, lambda text: _is(text, names))
        if row is None:
            await control.press("Escape")
            raise FillError(f"{field.label}: Oracle's list has no {names[0]!r}")
        await self.pace()
        await self._click_row(listbox, row, field)
        async for _ in until(self.settle_ms / 1000):
            if _is(await control.input_value(timeout=_LOOK_MS), [row]):
                return row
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

    async def detect_blockers(self, page: Page) -> list[str]:
        if not await self._gate_shown(page):
            blockers = await super().detect_blockers(page)
            return blockers + await self._unfinished(page) if self._filled else blockers
        common = await self._common_blockers(page, await read_signals(page))
        if self._problem is not None:
            return [*common, self._problem]
        if self.email and await page.locator(_PIN).count():
            return [*common, f"{ORACLE_CODE} {self.email}; finish this one in your own browser"]
        # The gate may be drawn after the URL changes, so the URL alone settles it.
        return [*common, ORACLE_EMAIL_GATE]

    async def _unfinished(self, page: Page) -> list[str]:
        found = []
        # Every section is in the page; only the one shown counts.
        if await page.locator(f"{_ESIGN} input:visible").count():
            found.append(ORACLE_ESIGN)
        labels: list[str] = await page.evaluate(_UNFINISHED_JS, _ESIGN)
        if labels:
            names = ", ".join(clean(label).rstrip(" *") for label in labels)
            found.append(f"{ORACLE_UNFINISHED}: {names}; finish them in your own browser")
        return found

    async def next_step(self, page: Page) -> bool:
        button = page.locator("[data-qa=applyFlowPaginationNextButton]")
        if not await button.count():
            return False
        self._filled = False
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
