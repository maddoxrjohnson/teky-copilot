import contextlib
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from datetime import datetime, timedelta
from typing import ClassVar, Protocol
from urllib.parse import urlsplit

from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Page

from teky.apply.entries import Job, School
from teky.apply.form import TEXT_KINDS as TEXT_KINDS  # noqa: PLC0414
from teky.apply.form import FieldKind, FormField
from teky.apply.profile import Schema
from teky.apply.sheet import Answer, Documents

Pace = Callable[[], Awaitable[None]]

POSTING_CLOSED = "the posting is no longer accepting applications"
SERVER_ERROR = "the job page answered a server error (HTTP {status}); try again later"
SITE_DOWN = "the site says it is down for maintenance or an outage; try again later"

GONE = frozenset({404, 410})
_STATUS_JS = "() => performance.getEntriesByType('navigation')[0]?.responseStatus ?? 0"


def host(url: str) -> str:
    return (urlsplit(url).hostname or "").lower()


class FillError(Exception):
    pass


class FieldFill(Schema):
    field_key: str
    label: str
    kind: FieldKind | None = None
    # What the control should show once filled: the option picked, the file's name, the text.
    expected: str | list[str]
    # What it shows, read back from the DOM after every field was filled.
    actual: str | list[str] | None = None
    ok: bool = False
    error: str | None = None


class FillReport(Schema):
    fields: list[FieldFill]

    @property
    def ok(self) -> bool:
        return all(f.ok for f in self.fields)

    @property
    def mismatches(self) -> list[FieldFill]:
        return [f for f in self.fields if not f.ok]

    @property
    def failed_uploads(self) -> dict[str, str]:
        """In the shape `escalation.decide` takes."""
        return {
            f.field_key: f.error or f"{f.label}: shows {f.actual!r}, not {f.expected!r}"
            for f in self.fields
            if f.kind == "file" and not f.ok
        }


CAPTCHA_AFTER_SUBMIT = "a CAPTCHA came up after clicking submit"
# Greenhouse emails the applicant a code to type in before it takes the application.
CODE_REQUESTED = "the site emailed a security code to enter before it takes the application"


class StepError(Exception):
    """The site wouldn't move on to the next step of its form."""


# A mail sent a moment before the time it is looked up from still counts as that step's.
INBOX_SLACK = timedelta(minutes=2)


# What asking a site for a new emailed code may take, its pause and click included.
RESEND_S = 5.0


class EmailCheck(Schema):
    # Whose mail to look for (the tenant's host), and how far back.
    tenant: str
    since: datetime
    # The link that sets a new password, rather than one that confirms the address.
    reset: bool = False
    # How many digits the page's code boxes take, where it has them.
    digits: int | None = None


class SubmitResult(Schema):
    confirmed: bool
    confirmation_text: str | None = None
    url: str
    # False when nothing was clicked, and `blocker` says why.
    clicked: bool = True
    blocker: str | None = None
    # The form was still on the same page, unconfirmed, when the result was read: the click
    # probably went nowhere. False when unsure.
    form_held: bool = False


class Adapter(Protocol):
    name: ClassVar[str]
    # A form spread over pages, each filled and left with Next before the last one submits.
    steps: ClassVar[bool]

    def matches(self, url: str) -> bool: ...

    async def open(self, page: Page, url: str) -> None: ...

    async def fields(self, page: Page) -> list[FormField]: ...

    async def new_fields(self, page: Page, known: Collection[str]) -> list[FormField]:
        """Questions the page has added since the ones keyed `known` were read, like which
        social platform once "Social media" is picked. A form that never adds any has none,
        and isn't read again."""
        ...

    async def fill(
        self,
        page: Page,
        answers: Sequence[Answer],
        files: Documents,
        *,
        fields: Sequence[FormField] | None = None,
        exact: bool = False,
    ) -> FillReport: ...

    async def submit(self, page: Page, *, after_code: bool = False) -> SubmitResult:
        """Click submit and wait for the outcome. `after_code`: resubmitting with the emailed
        code typed in, so the code boxes still on the page are no answer yet."""
        ...

    async def code_requested(self, page: Page) -> bool: ...

    async def enter_code(self, page: Page, code: str) -> None: ...

    async def detect_blockers(self, page: Page) -> list[str]: ...

    async def confirmed(self, page: Page) -> bool:
        """Whether the page is the site's word that the application went in."""
        ...

    async def next_step(self, page: Page) -> bool:
        """Move on to the form's next page; False on the last one, where only submit is left.
        Raises StepError when the site keeps the page."""
        ...

    def kept(self, field: FormField) -> bool:
        """Whether the site filled this in itself (Workday's read of the resume), so the
        answer is left as the page has it."""
        ...

    async def uncover(self, page: Page, field: FormField) -> FormField | None:
        """A pick covering a menu, taken off so the menu can be read; the field as it now
        stands, or None where the site can't."""
        ...

    def use_resume(self, jobs: Sequence[Job], schools: Sequence[School]) -> None:
        """The resume's jobs and schools, for a site that adds them through forms of its own."""
        ...

    async def add_entries(self, page: Page, wanted: Mapping[str, int]) -> list[str]:
        """Adds an entry to each section on the page, like Workday's Work Experience, until it
        has as many as `wanted` says; what's still short, as reasons."""
        ...

    async def email_check(self, page: Page) -> EmailCheck | None:
        """The site wants a link or code it emailed before it goes on."""
        ...

    async def verify_email(self, page: Page, proof: str) -> None: ...

    async def resend_code(self, page: Page) -> datetime | None:
        """Asks the site to email a new code; when it was asked, or None where it can't."""
        ...


async def status(page: Page) -> int:
    """The HTTP status the page's own navigation answered, 0 when it can't be read."""
    if not page.url.startswith(("http://", "https://")):
        return 0
    with contextlib.suppress(PlaywrightError):
        return int(await page.evaluate(_STATUS_JS))
    return 0
