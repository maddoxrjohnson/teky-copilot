import contextlib
import re
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import ClassVar
from urllib.parse import urlsplit

from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Page, Response

from teky.apply.adapters.base import EmailCheck, FillError, FillReport, host
from teky.apply.adapters.generic import GenericAdapter
from teky.apply.adapters.waiting import appears, moved_on, until
from teky.apply.browser import untraced
from teky.apply.escalation import read_signals
from teky.apply.form import FormField, clean
from teky.apply.sheet import Answer, Documents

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


def _section(url: str) -> str | None:
    match = _SECTION.search(urlsplit(url).path)
    return match.group(1) if match else None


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
        return [f for f in await super().fields(page) if not await self._in_esign(page, f)]

    async def _in_esign(self, page: Page, field: FormField) -> bool:
        with contextlib.suppress(PlaywrightError):
            return bool(
                await page.locator(field.key).first.evaluate(
                    "(el, esign) => !!el.closest(esign)", _ESIGN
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
        report = await super().fill(page, answers, files, fields=fields, exact=exact)
        self._filled = True
        return report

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
