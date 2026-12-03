import contextlib
import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import ClassVar, Protocol
from urllib.parse import urljoin, urlsplit

import structlog
from playwright._impl._api_structures import SetCookieParam
from playwright.async_api import Cookie, Locator, Page
from playwright.async_api import Error as PlaywrightError

from teky.apply.adapters.base import EmailCheck, FillError, host
from teky.apply.adapters.choices import first_choice, option_for
from teky.apply.adapters.generic import FILLABLE, GenericAdapter, check_only_among
from teky.apply.adapters.waiting import moved_on, until
from teky.apply.answers import US_STATES
from teky.apply.browser import untraced
from teky.apply.escalation import CONFIRMATION
from teky.apply.form import FormField, clean
from teky.apply.sheet import PATH, Answer, Documents, FileRef, equal_option, pick_option
from teky.apply.sign_in import google_cookie

log = structlog.get_logger()

GOOGLE_SIGN_IN = (
    "IBM wants a sign-in, and the Google login Teky keeps for it is missing or expired; run "
    "`teky sign-in google` and sign in once in the window it opens"
)
CODE_MISSING = "IBM emailed a sign-in code that Teky couldn't find in Gmail or that IBM didn't take"
IBM_LOGIN = "login.ibm.com"

# IBM's careers site is Avature, served under both names.
_HOME = "careers.ibm.com"
_HOSTS = frozenset({_HOME, "ibmglobal.avature.net"})
_LOGIN_HOSTS = frozenset({"login.ibm.com", "accounts.google.com"})
# The header's own "Sign in" link also goes to /careers/Login, without a job.
_APPLY = "a[href*='/careers/Login?jobId=']:visible, a[href*='/careers/ApplicationMethods']:visible"
_GOOGLE = "a[href*='enterpriseoidc']"
_FROM_DEVICE = "#methodButton--file"
_RESUME_FILE = "#resumeFile"
_RESUME_LABEL = "Upload CV file"
_CODE_BOX = "#otp:visible"
# Avature draws its dropdowns with select2: the real <select> is hidden and empty, and a
# span standing in for it opens a list fetched from the server.
_SELECT2_KEY = ".select2Container"
_SELECT2_RESULTS = (
    ".select2-container--open .select2-results__option[role=option]"
    ":not(.loading-results, .select2-results__message)"
)
_SELECT2_PAGE = 10
_SELECT2_EMPTY = ".select2-container--open .select2-results__message"
_SELECT2_SEARCH = ".select2-container--open .select2-search__field"
_SELECT2_JS = """() => [...document.querySelectorAll(".select2-selection--single[role=combobox]")]
  .filter((el) => el.offsetParent)
  .map((el) => {
    const id = [...el.classList].find((c) => c.startsWith("select2Container")).slice(16);
    const label = document.getElementById(el.getAttribute("aria-labelledby"))?.cloneNode(true);
    const extras = ".labelRequiredIcon, .screenReaderVisibility";
    label?.querySelectorAll(extras).forEach((n) => n.remove());
    const shown = document.getElementById(`select2-${id}-container`);
    const picked = shown && !shown.querySelector(".select2-selection__placeholder");
    return {
      key: `.select2Container${id}`,
      label: (label?.textContent || "").replace(/\\s+/g, " ").trim(),
      kind: "combobox",
      required: el.getAttribute("aria-required") === "true",
      current_value: picked ? (shown.getAttribute("title") || "").trim() || null : null,
    };
  })"""
# The question can sit in the field's label, or (IBM's privacy notice) in the text block
# just before a field whose label is empty.
_QUESTION_JS = """(key) => {
  const squash = (node) => {
    const copy = node?.cloneNode(true);
    const extras = ".labelRequiredIcon, .screenReaderVisibility";
    copy?.querySelectorAll(extras).forEach((n) => n.remove());
    return (copy?.textContent || "").replace(/\\s+/g, " ").replace(/\\s*\\*$/, "").trim();
  };
  const spec = document.querySelector(key)?.closest(".fieldSpec");
  return (squash(spec?.querySelector(".WizardFieldLabel")) || squash(spec?.previousElementSibling))
    .slice(0, 300);
}"""
# A list of entries (Work history) is a "dataset": a row per entry, and a hidden sample row.
_ROW = "fieldset.datasetField__row:not(.datasetField__row--sample)"
_SECTION_OF = """(heading) => /work|employ/i.test(heading) ? "Work Experience"
  : /education|school/i.test(heading) ? "Education"
  : /language/i.test(heading) ? "Languages" : null"""
_LISTS_JS = f"""() => [...document.querySelectorAll(".datasetField")]
  .filter((el) => el.offsetParent)
  .map((el) => {{
    const heading = el.querySelector(":scope > .WizardFieldLabel")?.firstChild?.textContent.trim();
    const content = el.querySelector(".datasetcontent");
    return {{
      id: content?.id,
      heading,
      section: ({_SECTION_OF})(heading || ""),
      rows: content ? content.querySelectorAll(":scope > {_ROW}").length : 0,
    }};
  }})
  .filter((l) => l.id && l.section)"""
# Each row's fields belong to "Work Experience 2" and so on, the way entries.py reads them.
_ENTRY_JS = f"""(keys) => keys.map((key) => {{
  let el;
  try {{ el = document.querySelector(key); }} catch {{ return null; }}
  const row = el?.closest("{_ROW}");
  const list = row?.closest(".datasetField");
  if (!row || !list) return null;
  const heading = list.querySelector(":scope > .WizardFieldLabel")?.firstChild?.textContent.trim();
  const section = ({_SECTION_OF})(heading || "");
  const rows = [...row.parentElement.querySelectorAll(":scope > {_ROW}")];
  return section ? `${{section}} ${{rows.indexOf(row) + 1}}` : null;
}})"""
# IBM puts what a question is about in a block of text above it: "Please indicate your day
# and month of birth" over two dropdowns labelled Month and Day, "This job role requires the
# below working arrangement: Hybrid" over "Can you meet this requirement?".
_CONTEXT_JS = """(keys) => keys.map((key) => {
  let el;
  try { el = document.querySelector(key); } catch { return null; }
  const squash = (node) => (node?.textContent || "").replace(/\\s+/g, " ").trim();
  let spec = el?.closest(".fieldSpec");
  for (let outer; (outer = spec?.parentElement?.closest(".fieldSpec")); ) spec = outer;
  // A date of birth's Month and Day boxes share one label over both.
  const own = squash(document.querySelector(`label[for="${CSS.escape(el.id)}"]`));
  const shared = squash(spec?.querySelector(".WizardFieldLabel"));
  if (shared && shared !== own && !shared.startsWith(own || "\\u0000")) return shared.slice(0, 400);
  let before = spec?.previousElementSibling;
  for (let step = 0; before && step < 3; step++, before = before.previousElementSibling) {
    if (before.hidden || !before.offsetParent) continue;
    if (before.querySelector("input:not([type=hidden]), select, textarea")) continue;
    const text = squash(before);
    if (text) return text.slice(0, 400);
  }
  return null;
})"""
_BAD_REQUEST = re.compile(r"^\s*Bad request\s*$")
_CHOOSE_METHOD = re.compile(r"choose a verification method", re.IGNORECASE)
_SEND_CODE = re.compile(r"^\s*send code\s*$", re.IGNORECASE)
_NEXT = "button[type=submit]:visible, input[type=submit]:visible"
_NEXT_TEXT = re.compile(r"(save (and|&) )?(continue|next)", re.IGNORECASE)
_ERRORS = ".fieldError:visible, .error:visible, [role=alert]:visible"
# TrustArc's cookie bar sits over the form's buttons and offers only "Accept All".
_HIDE_CONSENT = """
addEventListener("DOMContentLoaded", () => {
  const style = document.createElement("style");
  style.textContent = "#consent_blackbar, #truste-consent-track { display: none !important; }";
  document.head.append(style);
});
"""
SIGN_IN_TIMEOUT_S = 60.0


class SignIns(Protocol):
    """Where kept browser sign-ins live (services.sign_ins)."""

    def load(self, name: str) -> list[SetCookieParam]: ...

    def save(self, name: str, cookies: list[Cookie]) -> None: ...


@dataclass
class IbmAdapter(GenericAdapter):
    """IBM's careers site. Applying needs an IBMid, which Teky reaches with the Google login
    the person made once; the form is then a few pages, each left with Continue."""

    sign_ins: SignIns | None = None
    page_timeout_ms: float = 30_000
    # When IBMid was asked for the emailed code, so an older one in the inbox isn't taken.
    _code_since: datetime | None = field(default=None, init=False)
    _apply_url: str | None = field(default=None, init=False)
    # How many entries each list wants (Work Experience: 2), from the step's add_entries.
    _wanted: dict[str, int] = field(default_factory=dict, init=False)

    name: ClassVar[str] = "ibm"
    steps: ClassVar[bool] = True

    @classmethod
    def matches(cls, url: str) -> bool:
        return host(url) in _HOSTS

    def application_url(self, url: str) -> str:
        # IBMid always signs back in to careers.ibm.com; started on the Avature name, the
        # sign-in's state cookie is on the other host and IBM answers "Bad request".
        return urlsplit(url)._replace(netloc=_HOME).geturl()

    async def open(self, page: Page, url: str) -> None:
        await page.context.add_init_script(_HIDE_CONSENT)
        if self.sign_ins is not None and (cookies := self.sign_ins.load("google")):
            await page.context.add_cookies(cookies)
        await self._goto(page, self.application_url(url))
        apply = page.locator(_APPLY)
        await self._wait(apply.first)
        if await apply.count():
            href = await apply.first.get_attribute("href")
            self._apply_url = urljoin(page.url, href) if href else None
            await self.pace()
            await apply.first.click()
            # "load" alone can still be the posting's, before the click's navigation starts.
            with contextlib.suppress(PlaywrightError):
                await page.wait_for_url(
                    lambda url: "/JobDetail" not in urlsplit(url).path,
                    timeout=self.page_timeout_ms,
                )
        await page.wait_for_load_state("load")
        if host(page.url) in _LOGIN_HOSTS:
            await self._sign_in(page)
        if host(page.url) in _HOSTS:
            await self._signed_in(page)

    async def _sign_in(self, page: Page) -> None:
        google = page.locator(_GOOGLE)
        if self.sign_ins is None or not await self._wait(google.first):
            return
        # The hop through Google carries its session cookies; it stays out of the trace.
        async with untraced(page):
            await self.pace()
            self._code_since = datetime.now(UTC)
            await google.first.click()
            async for _ in until(SIGN_IN_TIMEOUT_S, every=0.5):
                if host(page.url) in _HOSTS or await self._code_box(page).count():
                    return
                await self._choose_email_code(page)

    async def _choose_email_code(self, page: Page) -> None:
        """IBMid asks how to prove it's him; an emailed code is the one Teky can read."""
        with contextlib.suppress(PlaywrightError):
            email = page.get_by_text("Email", exact=True)
            if await page.get_by_text(_CHOOSE_METHOD).count() and await email.count():
                await self.pace()
                self._code_since = datetime.now(UTC)
                await email.first.click()
            send = page.get_by_role("button", name=_SEND_CODE)
            if await send.count() and not await page.locator("#emailAddress").count():
                await self.pace()
                self._code_since = datetime.now(UTC)
                await send.first.click()

    def _code_box(self, page: Page) -> Locator:
        return page.locator(_CODE_BOX)

    async def _signed_in(self, page: Page) -> None:
        if self.sign_ins is not None:
            # Google may have refreshed its cookies on the way through.
            kept = [c for c in await page.context.cookies() if google_cookie(c)]
            self.sign_ins.save("google", kept)
        start = page.locator(_FROM_DEVICE)
        bad = page.get_by_text(_BAD_REQUEST)
        await self._wait(start.first.or_(bad.first))
        if await bad.count() and self._apply_url:
            # The careers page can start a second sign-in of its own that overwrites the
            # first's state, and IBM turns the first back. IBMid is signed in by now, so
            # asking again goes straight through.
            log.info("apply.ibm_bad_request_retry")
            await self._goto(page, self._apply_url)
            await self._wait(start.first)
        if await start.count():
            await self.pace()
            await start.first.click()

    async def new_fields(self, page: Page, known: Collection[str]) -> list[FormField]:
        return await self._read_again(page, known)

    async def fields(self, page: Page) -> list[FormField]:
        if self._wanted:
            await self._grow(page)
        # The upload's own label is the option picked ("From Device"); the heading over it
        # says what it's for.
        found = [
            f.model_copy(update={"label": _RESUME_LABEL}) if f.key == _RESUME_FILE else f
            for f in await super().fields(page)
        ]
        for index, f in enumerate(found):
            # A lone "I agree" radio is labelled by its option; the question is in the field's
            # own label above it.
            if f.options and f.label in f.options:
                question = await page.evaluate(
                    _QUESTION_JS, f.option_keys[0] if f.option_keys else f.key
                )
                if question:
                    found[index] = f.model_copy(update={"label": question})
        dropdowns = [FormField.model_validate(d) for d in await page.evaluate(_SELECT2_JS)]
        for index, dropdown in enumerate(dropdowns):
            options = await self._select2_options(page, dropdown)
            dropdowns[index] = dropdown.model_copy(update={"options": options})
        everything = found + dropdowns
        keys = [f.key for f in everything]
        sections = await page.evaluate(_ENTRY_JS, keys)
        contexts = await page.evaluate(_CONTEXT_JS, keys)
        return [
            f.model_copy(
                update={
                    "section": section or f.section,
                    "help_text": f.help_text or context or None,
                }
            )
            for f, section, context in zip(everything, sections, contexts, strict=True)
        ]

    async def add_entries(self, page: Page, wanted: Mapping[str, int]) -> list[str]:
        self._wanted = dict(wanted)
        return await self._grow(page)

    async def _grow(self, page: Page) -> list[str]:
        """Adds rows to each list on the page (Work history) until it has one per entry the
        resume has. A list can show up mid-page, once "past working experience" is Yes, so
        this runs again whenever the fields are read."""
        short: list[str] = []
        for listing in await page.evaluate(_LISTS_JS):
            want = self._wanted.get(listing["section"], 0)
            add = page.locator(f"[id='addRowFor_{listing['id']}']")
            rows = listing["rows"]
            while rows < want and await add.count():
                await self.pace()
                await add.first.click()
                rows += 1
            have = await page.locator(f"[id='{listing['id']}'] > {_ROW}").count()
            if have < want:
                short.append(f"IBM's {listing['heading']} has {have} rows, the resume has {want}")
        return short

    async def _select2_options(self, page: Page, field: FormField) -> list[str]:
        """What a dropdown offers, read by opening it: IBM loads the list only then. One that
        depends on another (State/Province on Country) can be empty until that's answered."""
        await page.locator(field.key).click()
        results = page.locator(_SELECT2_RESULTS)
        try:
            await results.first.wait_for(timeout=self.settle_ms)
            texts = [clean(t) for t in await results.all_inner_texts()]
        except PlaywrightError:
            texts = []
        await page.keyboard.press("Escape")
        # A long list comes a page at a time as it's scrolled; that one is searched instead.
        return [] if len(texts) >= _SELECT2_PAGE else [t for t in texts if t]

    async def _current(self, page: Page) -> dict[str, str | list[str] | None]:
        current = await super()._current(page)
        for dropdown in await page.evaluate(_SELECT2_JS):
            current[dropdown["key"]] = dropdown["current_value"]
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
        # A date box wants a whole day; entries give a job's month ("2025-05").
        month = isinstance(answer.value, str) and re.fullmatch(r"\d{4}-\d{2}", answer.value)
        if field.kind == "date" and month:
            answer = answer.model_copy(update={"value": f"{answer.value}-01"})
        if not field.key.startswith(_SELECT2_KEY):
            return await super()._fill_one(page, field, answer, files, current, exact=exact)
        if isinstance(answer.value, FileRef):
            raise FillError("a dropdown can't take a document")
        # The profile can say "VA" where the list says "Virginia".
        value = first_choice(answer.value)
        value = US_STATES.get(value.strip().upper(), value)
        if answer.sole_row:
            raise FillError("IBM's list can't be checked to offer just one row to accept")
        if answer.only_among:
            return await self._only_among(page, field, value, answer.only_among)
        # A menu path is never what a flat list says word for word, reviewed or not.
        exact = exact and PATH not in value
        if field.options and PATH not in value:
            value = option_for(field, value, exact=exact)
        if current == value:
            return value
        # A saved answer can be a path through nested menus ("Job Boards > Internet"); IBM's
        # list is flat, so each step is tried on its own, the last one first.
        steps = [value, *reversed([p.strip() for p in value.split(PATH.strip())])]
        tries = list(dict.fromkeys(s for s in steps if s))
        seen: list[str] = []
        for term in tries:
            texts = await self._search_select2(page, field, term)
            seen += [t for t in texts if t not in seen]
            choice = (term if term in texts else None) if exact else pick_option(texts, [term])
            if choice is not None:
                await page.locator(_SELECT2_RESULTS).nth(texts.index(choice)).click()
                return choice
            await page.keyboard.press("Escape")
        # IBM's search is literal: "Job Boards" finds nothing in a list that says "Job Board".
        # The unfiltered list is matched the way any other is.
        texts = await self._search_select2(page, field, "")
        choice = None if exact else pick_option(texts, tries)
        if choice is not None:
            await page.locator(_SELECT2_RESULTS).nth(texts.index(choice)).click()
            return choice
        await page.keyboard.press("Escape")
        seen = seen or texts
        shown = f"; it offers {', '.join(seen[:15])}" if seen else ""
        raise FillError(f"IBM's list has nothing for {value!r}{shown}")

    async def _only_among(
        self, page: Page, field: FormField, value: str, allowed: Sequence[str]
    ) -> str:
        """Picks a row equal to `value` from a list that offers only `allowed`. A search for
        "Yes" would hide every row but the ones starting with it."""
        texts = await self._search_select2(page, field, "")
        try:
            check_only_among(texts, allowed)
            choice = equal_option(texts, [value])
            if choice is None:
                raise FillError(f"IBM's list has no {value!r} row")
        except FillError:
            await page.keyboard.press("Escape")
            raise
        await page.locator(_SELECT2_RESULTS).nth(texts.index(choice)).click()
        return choice

    async def _search_select2(self, page: Page, field: FormField, term: str) -> list[str]:
        """Opens a dropdown, types `term` into its search if it has one, and reads what's left."""
        await page.locator(field.key).click()
        search = page.locator(_SELECT2_SEARCH)
        if await search.count():
            await search.fill("")
            await search.press_sequentially(term, delay=60)
        results = page.locator(_SELECT2_RESULTS)
        # IBM fetches the list again a moment after typing stops; until then the rows shown are
        # the unfiltered ones. Read once they say what was typed, or IBM says there's nothing.
        wanted = term.casefold()
        texts: list[str] = []
        async for _ in until(self.settle_ms / 1000):
            with contextlib.suppress(PlaywrightError):
                texts = [clean(t) for t in await results.all_inner_texts()]
                if texts and any(wanted in t.casefold() for t in texts):
                    return texts
                if await page.locator(_SELECT2_EMPTY).count():
                    return []
        return texts

    async def confirmed(self, page: Page) -> bool:
        # Every IBM page sits inside a form, so the generic "no form left" check never passes;
        # no fields to fill is what says the application is done.
        if await page.locator(FILLABLE).count():
            return False
        return bool(CONFIRMATION.search(await page.locator("body").inner_text()))

    async def email_check(self, page: Page) -> EmailCheck | None:
        if host(page.url) != IBM_LOGIN or not await self._code_box(page).count():
            return None
        return EmailCheck(tenant=IBM_LOGIN, since=self._code_since or datetime.now(UTC))

    async def verify_email(self, page: Page, proof: str) -> None:
        box = self._code_box(page)
        if not await box.count():
            raise FillError("IBM's code box is gone")
        async with untraced(page, proof):
            await box.first.press_sequentially(proof, delay=120)
            await self.pace()
            await box.first.press("Enter")
            try:
                await page.wait_for_url(
                    lambda url: host(url) in _HOSTS, timeout=SIGN_IN_TIMEOUT_S * 1000
                )
            except PlaywrightError as exc:
                raise FillError("IBM didn't take the emailed code") from exc
        await page.wait_for_load_state("load")
        await self._signed_in(page)

    async def _wait(self, target: Locator) -> bool:
        try:
            await target.wait_for(timeout=self.page_timeout_ms)
        except PlaywrightError:
            return False
        return True

    async def detect_blockers(self, page: Page) -> list[str]:
        blockers = await super().detect_blockers(page)
        if host(page.url) in _LOGIN_HOSTS:
            # The generic login-wall reading says the same thing less usefully.
            blockers = [b for b in blockers if "login" not in b]
            blockers.append(CODE_MISSING if await self._code_box(page).count() else GOOGLE_SIGN_IN)
        return blockers

    async def next_step(self, page: Page) -> bool:
        buttons = page.locator(_NEXT)
        texts = [clean(t) for t in await buttons.all_inner_texts()]
        hits = [i for i, t in enumerate(texts) if _NEXT_TEXT.fullmatch(t)]
        if not hits:
            return False
        before = await self._step_marker(page)
        await self.pace()
        await buttons.nth(hits[0]).click()

        async def moved() -> bool:
            await page.wait_for_load_state("load")
            return await self._step_marker(page) != before

        async def errors() -> list[str]:
            return [e for t in await page.locator(_ERRORS).all_inner_texts() if (e := clean(t))]

        await moved_on(
            page,
            moved,
            errors,
            timeout_ms=self.page_timeout_ms,
            settle_ms=self.settle_ms,
            kept="IBM kept the page",
            stuck="IBM didn't move on to the next page",
        )
        return True

    async def _step_marker(self, page: Page) -> str:
        """What tells one page of the form from the next: the address and the visible fields."""
        names = await page.evaluate(
            """() => [...document.querySelectorAll("input, select, textarea")]
                .filter((el) => el.offsetParent).map((el) => el.name || el.id).join(",")"""
        )
        return f"{page.url}|{names}"
