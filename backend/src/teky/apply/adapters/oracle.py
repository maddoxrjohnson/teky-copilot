import contextlib
import re
from dataclasses import dataclass
from typing import ClassVar
from urllib.parse import urlsplit

from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Page

from teky.apply.adapters.base import host
from teky.apply.adapters.generic import GenericAdapter
from teky.apply.escalation import read_signals
from teky.apply.form import FormField

ORACLE_EMAIL_GATE = (
    "Oracle asks for your email and terms consent before the form; "
    "finish this one in your own browser"
)
_PATH = "/hcmUI/CandidateExperience/"
_GATE_PATH = re.compile(r"/hcmUI/CandidateExperience/.+/apply/email")
_GATE = "quick-email-verification-form, input[name=primary-email], #legal-disclaimer-checkbox"


@dataclass
class OracleAdapter(GenericAdapter):
    """Oracle Cloud HCM Candidate Experience postings. Apply leads to an email and terms gate
    that ends in a PIN mailed to the applicant, so Teky stops there for a person."""

    name: ClassVar[str] = "oracle"

    @classmethod
    def matches(cls, url: str) -> bool:
        return host(url).endswith(".oraclecloud.com") and _PATH in urlsplit(url).path

    async def open(self, page: Page, url: str) -> None:
        await super().open(page, url)
        with contextlib.suppress(PlaywrightError):
            await page.wait_for_function(
                "([gate]) => location.pathname.includes('/apply/') || document.querySelector(gate)",
                arg=[_GATE],
                timeout=self.form_timeout_ms,
            )

    async def fields(self, page: Page) -> list[FormField]:
        return [] if await self._gate_shown(page) else await super().fields(page)

    async def detect_blockers(self, page: Page) -> list[str]:
        if not await self._gate_shown(page):
            return await super().detect_blockers(page)
        # The gate may be drawn after the URL changes, so the URL alone settles it.
        return [*await self._common_blockers(page, await read_signals(page)), ORACLE_EMAIL_GATE]

    async def _gate_shown(self, page: Page) -> bool:
        return bool(_GATE_PATH.search(urlsplit(page.url).path)) or bool(
            await page.locator(_GATE).count()
        )
