from typing import ClassVar
from urllib.parse import urlsplit, urlunsplit

from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Page

from teky.apply.adapters.base import WORKDAY_ACCOUNT, SubmitResult
from teky.apply.adapters.generic import GenericAdapter
from teky.apply.form import FormField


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


class AshbyAdapter(GenericAdapter):
    name: ClassVar[str] = "ashby"
    form_selector: ClassVar[str | None] = ".ashby-application-form-container form"
    submit_selector: ClassVar[str | None] = ".ashby-application-form-submit-button"

    def matches(self, url: str) -> bool:
        return _host(url) == "jobs.ashbyhq.com"

    def application_url(self, url: str) -> str:
        # Ashby's posting page puts the form on a tab of its own, at <posting>/application.
        return _with_last_segment(url, "application") if self.matches(url) else url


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

    async def submit(self, page: Page) -> SubmitResult:
        return SubmitResult(confirmed=False, url=page.url, clicked=False, blocker=WORKDAY_ACCOUNT)
