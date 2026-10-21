import re
from typing import ClassVar
from urllib.parse import urljoin, urlsplit, urlunsplit

from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Page

from teky.apply.adapters.base import WORKDAY_ACCOUNT, SubmitResult
from teky.apply.adapters.generic import CLOSED_POSTING, SUBMITS_JS, GenericAdapter
from teky.apply.form import FormField, clean


def _host(url: str) -> str:
    return (urlsplit(url).hostname or "").lower()


def _with_last_segment(url: str, segment: str) -> str:
    """`https://jobs.lever.co/acme/123` -> `https://jobs.lever.co/acme/123/apply`."""
    parts = urlsplit(url)
    path = parts.path.rstrip("/")
    if not path.endswith(f"/{segment}"):
        path = f"{path}/{segment}"
    return urlunsplit(parts._replace(path=path, fragment=""))


class GreenhouseAdapter(GenericAdapter):
    name: ClassVar[str] = "greenhouse"
    form_selector: ClassVar[str | None] = "#application-form, #application_form"
    submit_selector: ClassVar[str | None] = (
        "#application-form button[type=submit], #application_form #submit_app"
    )
    # "A verification code was sent to ... enter the 8-character code": one box per character.
    code_selector: ClassVar[str | None] = "input[id^=security-input-]"

    def matches(self, url: str) -> bool:
        host = _host(url)
        return host == "greenhouse.io" or host.endswith(".greenhouse.io")

    async def open(self, page: Page, url: str) -> None:
        await super().open(page, url)
        form = page.locator(self.form_selector or "form").first
        if not await form.is_visible():
            # Some boards keep the form folded under an "Apply" button at the top.
            await self._follow_apply(page)
        await form.scroll_into_view_if_needed()

    async def _read_back(
        self, page: Page, field: FormField, current: str | list[str] | None
    ) -> str | list[str] | None:
        if field.kind == "file" and current is None:
            # The newer boards drop the file input once it has the file and show its name.
            shown = page.locator(f"{_upload_group(field)} .file-upload__filename")
            if await shown.count():
                return clean(await shown.first.inner_text()) or None
        if field.key == "#country" and isinstance(current, str) and current.startswith("+"):
            # The phone country picker shows only a flag and the dialing code once chosen; the
            # phone box beside it names the country.
            selected = await page.locator(".iti__selected-country").first.get_attribute(
                "aria-label"
            )
            if selected and (named := _ITI_SELECTED.search(selected)):
                return f"{named['country']} {named['code']}"
        return await super()._read_back(page, field, current)

    async def upload_shown(self, page: Page, field: FormField, filename: str) -> bool:
        shown = page.locator(f"{_upload_group(field)} .file-upload__filename")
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

    def matches(self, url: str) -> bool:
        return _host(url) in ("jobs.lever.co", "jobs.eu.lever.co")

    def application_url(self, url: str) -> str:
        # The posting page only links to the form, which lives at <posting>/apply.
        return _with_last_segment(url, "apply") if self.matches(url) else url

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


# Ashby renders the form with script and no <form> element; these are its own class names.
_ASHBY_FORM = (
    ".ashby-application-form-container, .ashby-application-form-section-container,"
    " .ashby-application-form-field-entry"
)
_AUTOFILL = ".ashby-application-form-autofill-uploader"
_ASHBY_TAB = (
    "a#job-application-form, a[role=tab][href$='/application'],"
    " .ashby-job-posting-right-pane-application-tab"
)


class AshbyAdapter(GenericAdapter):
    name: ClassVar[str] = "ashby"
    form_selector: ClassVar[str | None] = _ASHBY_FORM
    submit_selector: ClassVar[str | None] = ".ashby-application-form-submit-button"
    # The page is a script that fetches the posting before it draws anything.
    form_timeout_ms: ClassVar[float] = 30_000

    def matches(self, url: str) -> bool:
        return _host(url) == "jobs.ashbyhq.com"

    def application_url(self, url: str) -> str:
        # Ashby's posting page puts the form on a tab of its own, at <posting>/application.
        return _with_last_segment(url, "application") if self.matches(url) else url

    async def open(self, page: Page, url: str) -> None:
        await self._goto(page, self.application_url(url))
        form = page.locator(_ASHBY_FORM).first
        closed = page.get_by_text(CLOSED_POSTING).first
        tab = page.locator(_ASHBY_TAB).first
        await (
            form.or_(closed).or_(tab).first.wait_for(state="attached", timeout=self.form_timeout_ms)
        )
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

    async def fields(self, page: Page) -> list[FormField]:
        # "Autofill from resume" isn't a question: a file dropped there makes Ashby rewrite the
        # answers already typed in. The real resume field comes after it.
        fields = await super().fields(page)
        return [
            f
            for f in fields
            if not await page.locator(f.key).first.evaluate(f"el => !!el.closest({_AUTOFILL!r})")
        ]


class WorkdayAdapter(GenericAdapter):
    """Workday wants an account per company before it shows a form. Making one is the
    person's call, so this adapter only recognises the site and says so."""

    name: ClassVar[str] = "workday"

    def matches(self, url: str) -> bool:
        host = _host(url)
        return any(
            host == d or host.endswith(f".{d}")
            for d in ("myworkdayjobs.com", "myworkdaysite.com", "myworkday.com")
        )

    async def fields(self, page: Page) -> list[FormField]:
        return []

    async def detect_blockers(self, page: Page) -> list[str]:
        blockers = await super().detect_blockers(page)
        return blockers if WORKDAY_ACCOUNT in blockers else [*blockers, WORKDAY_ACCOUNT]

    async def submit(self, page: Page, *, after_code: bool = False) -> SubmitResult:
        return SubmitResult(confirmed=False, url=page.url, clicked=False, blocker=WORKDAY_ACCOUNT)
