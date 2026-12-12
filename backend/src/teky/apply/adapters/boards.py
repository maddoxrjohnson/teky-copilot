import re
import time
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import ClassVar
from urllib.parse import parse_qs, urljoin, urlsplit, urlunsplit

import structlog
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Locator, Page, Response
from playwright.async_api import TimeoutError as PlaywrightTimeoutError

from teky.apply.adapters.base import TEXT_KINDS, FillError, host
from teky.apply.adapters.generic import CLOSED_POSTING, GenericAdapter
from teky.apply.form import SUBMITS_JS, FormField, clean
from teky.apply.sheet import Answer, Documents, name_key, pick_option

log = structlog.get_logger()


def _with_last_segment(url: str, segment: str) -> str:
    """`https://jobs.lever.co/acme/123` -> `https://jobs.lever.co/acme/123/apply`."""
    parts = urlsplit(url)
    path = parts.path.rstrip("/")
    if not path.endswith(f"/{segment}"):
        path = f"{path}/{segment}"
    return urlunsplit(parts._replace(path=path, fragment=""))


def redirected_to_closed_board(urls: Iterable[str]) -> bool:
    """A taken-down posting redirects to its board with `?error=...`, answering 200. A form
    sent back to its own job page after a failed check uses the same query, so those don't count."""
    for url in urls:
        parts = urlsplit(url)
        if (
            GreenhouseAdapter.matches(url)
            and "error" in parse_qs(parts.query, keep_blank_values=True)
            and "/jobs/" not in parts.path
        ):
            return True
    return False


@dataclass
class GreenhouseAdapter(GenericAdapter):
    name: ClassVar[str] = "greenhouse"
    form_selector: ClassVar[str | None] = "#application-form, #application_form"
    submit_selector: ClassVar[str | None] = (
        "#application-form button[type=submit], #application_form #submit_app"
    )
    # "A verification code was sent to ... enter the 8-character code": one box per character.
    code_selector: ClassVar[str | None] = "input[id^=security-input-]"

    _closed_by_redirect: bool = field(default=False, init=False, repr=False)

    @classmethod
    def matches(cls, url: str) -> bool:
        name = host(url)
        return name == "greenhouse.io" or name.endswith(".greenhouse.io")

    async def _goto(self, page: Page, url: str) -> Response | None:
        response = await super()._goto(page, url)
        came_through = [page.url]
        request = response.request if response else None
        while request := request.redirected_from if request else None:
            came_through.append(request.url)
        self._closed_by_redirect = redirected_to_closed_board(came_through)
        return response

    async def _answered_error(self, page: Page) -> bool:
        return self._closed_by_redirect or await super()._answered_error(page)

    async def _closed(self, page: Page) -> bool:
        return self._closed_by_redirect or await super()._closed(page)

    async def open(self, page: Page, url: str) -> None:
        await super().open(page, url)
        if await self._answered_error(page) or await self._says_down(page):
            return
        form = page.locator(self.form_selector or "form").first
        if not await form.is_visible():
            # Some boards keep the form folded under an "Apply" button at the top.
            await self._follow_apply(page)
        await self._scroll_to(page, form)

    async def _scroll_to(self, page: Page, form: Locator) -> None:
        # The React boards re-mount the form after load; an action already holding the old
        # element fails with "not attached" instead of finding the new one, so try again.
        deadline = time.monotonic() + self.form_timeout_ms / 1000
        while True:
            try:
                await form.scroll_into_view_if_needed()
                return
            except PlaywrightError as error:
                if "not attached to the dom" not in str(error).lower():
                    raise
                if time.monotonic() >= deadline:
                    raise
            await page.wait_for_timeout(100)

    async def _form_shown(self, page: Page) -> bool:
        # The board's own search and filters, left on the page once a posting is gone, aren't
        # an application.
        return bool(await page.locator(self.form_selector or "form").count())

    async def _read_back(
        self, page: Page, field: FormField, current: str | list[str] | None
    ) -> str | list[str] | None:
        if field.key == "#country" and isinstance(current, str) and current.startswith("+"):
            # The phone country picker shows only a flag and the dialing code once chosen; the
            # phone box beside it names the country.
            selected = await page.locator(".iti__selected-country").first.get_attribute(
                "aria-label"
            )
            if selected and (named := _ITI_SELECTED.search(selected)):
                return f"{named['country']} {named['code']}"
        return await super()._read_back(page, field, current)

    async def _upload_name(self, page: Page, field: FormField) -> Locator:
        # The newer boards drop the file input once it has the file and show its name.
        return page.locator(f"{_upload_group(field)} .file-upload__filename")

    async def upload_shown(self, page: Page, field: FormField, filename: str) -> bool:
        shown = await self._upload_name(page, field)
        if not await shown.count():
            return True
        return filename in clean(await shown.first.inner_text())


# "Change country, selected United States (+1)"
_ITI_SELECTED = re.compile(r"selected (?P<country>.+?) \((?P<code>\+\d+)\)")


def _upload_group(field: FormField) -> str:
    # The newer Greenhouse upload is a group labelled "upload-label-<input id>".
    name = field.key.removeprefix("#")
    return f'[aria-labelledby="upload-label-{name}"]'


class LeverAdapter(GenericAdapter):
    name: ClassVar[str] = "lever"
    form_selector: ClassVar[str | None] = "#application-form"
    submit_selector: ClassVar[str | None] = "#btn-submit"

    @classmethod
    def matches(cls, url: str) -> bool:
        return host(url) in ("jobs.lever.co", "jobs.eu.lever.co")

    def application_url(self, url: str) -> str:
        # The posting page only links to the form, which lives at <posting>/apply.
        return _with_last_segment(url, "apply") if self.matches(url) else url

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
        control = page.locator(field.key)
        if (
            field.kind in TEXT_KINDS
            and isinstance(answer.value, str)
            and await control.evaluate(f"el => el.matches({_LOCATION!r})")
        ):
            return await self._locate(page, control, answer.value)
        if field.kind == "file":
            result = await super()._fill_one(page, field, answer, files, current, exact=exact)
            await self._wait_for_resume_read(page)
            return result
        return await super()._fill_one(page, field, answer, files, current, exact=exact)

    async def _wait_for_resume_read(self, page: Page) -> None:
        """Lever reads the resume in the background and writes its city into the location box
        when done, which would land in the middle of our typing there."""
        working = page.locator(_RESUME_WORKING)
        if not await working.is_visible():
            return
        try:
            await working.wait_for(state="hidden", timeout=_RESUME_READ_MS)
        except PlaywrightTimeoutError:
            log.info("apply.lever_resume_read_slow")

    async def _locate(self, page: Page, control: Locator, value: str) -> str:
        """Lever's location box only keeps a place picked from its own search: a blur while
        the search is open empties it, and only key presses start a search."""
        search = value.split(",", maxsplit=1)[0].strip()
        shown = await control.input_value()
        # Only the whole answer: Lever's resume read may have picked a same-named city elsewhere.
        if await page.locator(_PICKED).input_value() and pick_option([shown], [value], close=False):
            return shown
        # Results left open from an earlier search would satisfy the wait below before the new
        # one runs; Lever's own blur handler empties them.
        if await page.locator(_DROPDOWN).first.is_visible():
            await control.blur()
        await control.fill("")
        await control.press_sequentially(search, delay=120)
        places = page.locator(_PLACES)
        found = page.locator(_NOTHING_FOUND).or_(places).first
        try:
            # The search waits half a second after the last key before it asks Lever.
            await found.wait_for(timeout=_SEARCH_MS)
        except PlaywrightError as exc:
            await control.blur()
            raise FillError(f"Lever suggested nothing for {search!r}") from exc
        texts = [clean(t) for t in await places.all_inner_texts()]
        choice = pick_option(texts, [value, search])
        if choice is None:
            await control.blur()
            if not texts:
                raise FillError(f"Lever found no location for {search!r}")
            raise FillError(f"none of Lever's places match {value!r}: {', '.join(texts)}")
        # A click starts with the mousedown Lever listens for, before the box loses focus.
        await places.nth(texts.index(choice)).click()
        return choice

    async def upload_shown(self, page: Page, field: FormField, filename: str) -> bool:
        # Lever swaps its "ATTACH RESUME/CV" caption for the file's name once it has it.
        shown = page.locator(f"label:has({field.key}) .filename")
        if not await shown.count():
            return True
        try:
            await shown.filter(has_text=filename).wait_for(timeout=self.settle_ms)
        except PlaywrightError:
            return False
        return True


_LOCATION = "input.location-input"
_RESUME_WORKING = ".resume-upload-working"
_RESUME_READ_MS = 20_000
_PICKED = "#selected-location"
_DROPDOWN = ".dropdown-container"
_PLACES = ".dropdown-results .dropdown-location"
_NOTHING_FOUND = ".dropdown-no-results:visible"
# Lever's place search usually answers within a second but has taken 6-11 s.
_SEARCH_MS = 20_000


# Ashby renders the form with script and no <form> element; these are its own class names.
_ASHBY_FORM = (
    ".ashby-application-form-container, .ashby-application-form-section-container,"
    " .ashby-application-form-field-entry"
)
# Ashby has used both wrapper names for the autofill uploader.
_AUTOFILL = (
    ".ashby-application-form-autofill-uploader, .ashby-application-form-autofill-pane,"
    " .ashby-application-form-autofill-input-root"
)
_ASHBY_TAB = (
    "a#job-application-form, a[role=tab][href$='/application'],"
    " .ashby-job-posting-right-pane-application-tab"
)
# Each row of Ashby's school search gives the school's country and web address after its name.
_ROW_NAMES_JS = """rows => rows.map(r => [
  r.querySelector("[class*=canonicalSchoolResultName]")?.innerText ?? "", r.innerText,
])"""


class AshbyAdapter(GenericAdapter):
    name: ClassVar[str] = "ashby"
    form_selector: ClassVar[str | None] = _ASHBY_FORM
    submit_selector: ClassVar[str | None] = ".ashby-application-form-submit-button"
    # The page is a script that fetches the posting before it draws anything.
    form_timeout_ms: ClassVar[float] = 30_000

    @classmethod
    def matches(cls, url: str) -> bool:
        return host(url) == "jobs.ashbyhq.com"

    def application_url(self, url: str) -> str:
        # Ashby's posting page puts the form on a tab of its own, at <posting>/application.
        return _with_last_segment(url, "application") if self.matches(url) else url

    async def open(self, page: Page, url: str) -> None:
        await self._goto(page, self.application_url(url))
        form = page.locator(_ASHBY_FORM).first
        closed = page.get_by_text(CLOSED_POSTING).first
        tab = page.locator(_ASHBY_TAB).first
        await self._wait_for_form(page, form.or_(tab), also=closed, wait_ms=self.form_timeout_ms)
        # The overview's description can carry closed-sounding words, so the tab wins.
        if await form.count() or not await tab.count():
            return
        # Still on the overview: go to the Application tab's own address, or switch to it in
        # place when it has none.
        link = page.locator(f"{_ASHBY_TAB} >> xpath=ancestor-or-self::a[@href]").first
        href = await link.get_attribute("href") if await link.count() else None
        target = urljoin(page.url, href) if href else None
        if target and target.split("#")[0] != page.url.split("#")[0]:
            await self._goto(page, target)
        else:
            # Opening must never send anything, so only a link or a tab gets clicked.
            control = page.locator(
                f"{_ASHBY_TAB} >> xpath=ancestor-or-self::*[self::a or @role='tab']"
            ).first
            if not await control.count() or await control.evaluate(SUBMITS_JS):
                return
            await control.click()
        await form.or_(closed).first.wait_for(state="attached", timeout=self.form_timeout_ms)

    async def _row_texts(self, options: Locator) -> list[str]:
        rows = [
            (clean(name), clean(whole)) for name, whole in await options.evaluate_all(_ROW_NAMES_JS)
        ]
        keys = [name_key(name) for name, _ in rows]
        # Two schools of one name are told apart only by the rest of their rows; names are
        # compared the way rows are matched, so "St. Thomas" and "St Thomas" are one name.
        return [name if name and keys.count(name_key(name)) == 1 else whole for name, whole in rows]

    async def fields(self, page: Page) -> list[FormField]:
        # "Autofill from resume" isn't a question: a file dropped there makes Ashby rewrite the
        # answers already typed in. The real resume field comes after it.
        fields = await super().fields(page)
        return [
            f
            for f in fields
            if not await page.locator(f.key).first.evaluate(f"el => !!el.closest({_AUTOFILL!r})")
        ]
