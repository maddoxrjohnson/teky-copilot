import contextlib
import re
from dataclasses import dataclass, field
from typing import ClassVar
from urllib.parse import parse_qs, urlsplit

from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Page

from teky.apply.adapters.base import GONE, POSTING_CLOSED, SubmitResult, host, status
from teky.apply.adapters.generic import GenericAdapter
from teky.apply.escalation import read_signals
from teky.apply.form import FormField
from teky.ats.base import HOST_LABEL
from teky.ats.taleo import RESERVED_SECTIONS, VENDOR_LABELS

TALEO_ACCOUNT_START = "Taleo needs an account at "
TALEO_UNKNOWN_START = "Taleo's apply page at "
_SIGN_IN_NAME = "#dialogTemplate-dialogForm-login-name1"
_SECTION_PATH = re.compile(r"^/careersection/([A-Za-z0-9_-]{1,64})/[A-Za-z]+\.ftl$")
_JOB = re.compile(r"[A-Za-z0-9._-]{1,64}")
_SIGN_IN_PATH = "/careersection/iam/accessmanagement/login.jsf"


def taleo_account(site: str) -> str:
    return (
        f"{TALEO_ACCOUNT_START}{site}; Teky doesn't make Taleo accounts yet, "
        "so finish this one in your own browser"
    )


def taleo_unknown(site: str) -> str:
    return (
        f"{TALEO_UNKNOWN_START}{site} didn't show its sign-in; finish this one in your own browser"
    )


def _tenant_host(url: str) -> str | None:
    parts = urlsplit(url)
    name = (parts.hostname or "").lower()
    label, _, rest = name.partition(".")
    if parts.scheme not in ("http", "https") or rest != "taleo.net":
        return None
    if not HOST_LABEL.match(label) or label in VENDOR_LABELS:
        return None
    return name if parts.path.lower().startswith("/careersection/") else None


def _apply_page(url: str) -> str | None:
    """The job's apply page, whatever Taleo page of it the link was saved at. A link that is
    only the sign-in carries the page it leads to, percent-encoded, in its query."""
    site = _tenant_host(url)
    if site is None:
        return None
    parts = urlsplit(url)
    if parts.path.lower() == _SIGN_IN_PATH.lower():
        target = parse_qs(parts.query).get("redirectionURI", [""])[0]
        if host(target) != site:
            return None
        parts = urlsplit(target)
    section = _SECTION_PATH.fullmatch(parts.path)
    job = parse_qs(parts.query).get("job", [""])[0]
    if not section or section[1].lower() in RESERVED_SECTIONS or not _JOB.fullmatch(job):
        return None
    return f"https://{site}/careersection/{section[1]}/jobapply.ftl?job={job}&lang=en"


@dataclass
class TaleoAdapter(GenericAdapter):
    """Taleo career sections (`<tenant>.taleo.net/careersection/<section>`). Applying needs an
    account on the tenant's own host, which Teky doesn't make yet, so this opens the apply
    page, sees where Taleo sends it (the sign-in) and stops there without typing or clicking."""

    name: ClassVar[str] = "taleo"
    _site: str | None = field(default=None, init=False, repr=False)

    @classmethod
    def matches(cls, url: str) -> bool:
        return _tenant_host(url) is not None

    def application_url(self, url: str) -> str:
        return _apply_page(url) or url

    async def open(self, page: Page, url: str) -> None:
        self._site = _tenant_host(url)
        target = _apply_page(url)
        # A search page or a link with no job number stays unopened.
        if target is None:
            return
        response = await self._goto(page, target)
        if response is not None and response.status in GONE:
            return
        # Taleo answers with a script that moves the window to its sign-in; waiting for the
        # sign-in's own box outlasts that.
        with contextlib.suppress(PlaywrightError):
            await page.locator(_SIGN_IN_NAME).wait_for(
                state="attached", timeout=self.form_timeout_ms
            )

    async def fields(self, page: Page) -> list[FormField]:
        return []

    async def detect_blockers(self, page: Page) -> list[str]:
        signals = await read_signals(page)
        blockers = [f"{signals.captcha} challenge"] if signals.captcha else []
        site = host(page.url) or self._site or "this site"
        if await status(page) in GONE:
            blockers.append(POSTING_CLOSED)
        elif await _count(page, _SIGN_IN_NAME):
            blockers.append(taleo_account(site))
        else:
            blockers.append(taleo_unknown(site))
        return blockers

    async def submit(self, page: Page, *, after_code: bool = False) -> SubmitResult:
        blocker = taleo_account(host(page.url) or "this site")
        return SubmitResult(confirmed=False, url=page.url, clicked=False, blocker=blocker)


async def _count(page: Page, selector: str) -> int:
    with contextlib.suppress(PlaywrightError):
        return await page.locator(selector).count()
    return 0
