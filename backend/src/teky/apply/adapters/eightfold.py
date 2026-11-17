import contextlib
import re
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import ClassVar
from urllib.parse import urlsplit

from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Locator, Page, Response

from teky.apply.adapters.base import FillError, FillReport
from teky.apply.adapters.choices import menu_for
from teky.apply.adapters.generic import GenericAdapter
from teky.apply.adapters.waiting import until
from teky.apply.form import (
    REQUIRED_MARK,
    SUBMITS_JS,
    FormField,
    clean,
    close_menus,
    extract_fields,
)
from teky.apply.sheet import Answer, Documents, FileRef

# Eightfold won't take a resume until its privacy notice is agreed to.
_AGREE = "#confirmUploadResume"
_AGREE_DIALOG = f"[role=dialog]:has({_AGREE})"
_FORM = "#apply-form-container"
_COMPLETED = re.compile(r"upload completed", re.IGNORECASE)


def _uploaded(response: Response) -> bool:
    return response.request.method == "POST" and urlsplit(response.url).path.endswith(
        "/resume_upload"
    )


# Eightfold numbers its dropdowns ("#dropdown-12reference") in the order the page drew them,
# which differs from one load to the next, so a saved answer could land on another question.
# Each question's wrapper carries a lasting id instead. A radio group points its
# aria-labelledby at an element that isn't there; the question is in "<group id>_label".
_STABLE_JS = """([keys, form]) => keys.map((key) => {
  let el = null;
  try { el = document.querySelector(key); } catch (e) { return {}; }
  if (!el) return {};
  if (el.type === "file") {
    const files = document.querySelectorAll(`${form} input[type=file]`);
    return files.length === 1 && files[0] === el ? { key: `${form} input[type=file]` } : {};
  }
  if (el.type === "radio") {
    const group = el.closest("[role=radiogroup][id]");
    const label = group && document.getElementById(`${group.id}_label`);
    // Eightfold marks a required question with a class on its label, not an asterisk.
    if (!label) return {};
    return { label: label.innerText, required: /(^|\\s)required(\\s|-|$)/i.test(label.className) };
  }
  if (el.getAttribute("role") !== "combobox" || !/^dropdown-\\d+reference/.test(key.slice(1))) {
    return {};
  }
  let wrapper = el.parentElement;
  while (wrapper && !(wrapper.id && wrapper.dataset.testId === wrapper.id)) {
    wrapper = wrapper.parentElement;
  }
  if (!wrapper) return {};
  const stable = `#${CSS.escape(wrapper.id)} input[role=combobox]`;
  const same = document.querySelectorAll(stable);
  return same.length === 1 && same[0] === el ? { key: stable } : {};
})"""


@dataclass
class EightfoldAdapter(GenericAdapter):
    """Eightfold's careers sites (`<company>.eightfold.ai/careers`), like Lockheed Martin's.
    One page, no account."""

    name: ClassVar[str] = "eightfold"
    form_timeout_ms: ClassVar[float] = 30_000
    upload_timeout_ms: float = 30_000

    @classmethod
    def matches(cls, url: str) -> bool:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
        return host.endswith(".eightfold.ai") and parts.path.startswith("/careers")

    async def fields(self, page: Page) -> list[FormField]:
        return await self._stable(page, await super().fields(page))

    async def new_fields(self, page: Page, known: Collection[str]) -> list[FormField]:
        return await self._read_again(page, known)

    async def _current(self, page: Page) -> dict[str, str | list[str] | None]:
        fields = await self._stable(page, await extract_fields(page, probe=False))
        return {f.key: f.current_value for f in fields}

    async def _stable(self, page: Page, fields: list[FormField]) -> list[FormField]:
        found: list[dict[str, str | bool]] = await page.evaluate(
            _STABLE_JS, [[f.key for f in fields], _FORM]
        )
        stable = []
        for field, got in zip(fields, found, strict=True):
            update: dict[str, str | bool] = {"key": got.get("key", field.key)}
            if isinstance(label := got.get("label"), str):
                text = clean(label)
                update["label"] = REQUIRED_MARK.sub("", text)
                update["required"] = (
                    field.required or got.get("required") is True or text != update["label"]
                )
            stable.append(field.model_copy(update=update))
        return stable

    async def fill(
        self,
        page: Page,
        answers: Sequence[Answer],
        files: Documents,
        *,
        fields: Sequence[FormField] | None = None,
        exact: bool = False,
    ) -> FillReport:
        # Eightfold reads the resume into the contact boxes, over whatever was typed there.
        first = sorted(answers, key=lambda a: not isinstance(a.value, FileRef))
        return await super().fill(page, first, files, fields=fields, exact=exact)

    async def _pick(
        self, page: Page, control: Locator, option: str, fallbacks: Sequence[str] = ()
    ) -> str:
        # A click on a choice can go unheard, menu left open, when it comes as the text box
        # filled just before is checked and the form shifts under it; so it's looked at again.
        picked = option
        for _ in range(2):
            picked = await super()._pick(page, control, option, fallbacks)
            if not await (await menu_for(page, control)).is_visible():
                return picked
            await close_menus(page, self.settle_ms)
        return picked

    async def _attach(self, page: Page, field: FormField, path: Path) -> str:
        sent: list[Response] = []

        def heard(response: Response) -> None:
            if _uploaded(response):
                sent.append(response)

        page.on("response", heard)
        try:
            await page.locator(field.key).set_input_files(path)
            # The notice can come up late, and nothing goes up until it's agreed to.
            async for _ in until(self.upload_timeout_ms / 1000):
                if sent:
                    break
                await self._agree(page)
            if not sent:
                raise FillError("the resume never went up to Eightfold")
        finally:
            page.remove_listener("response", heard)
        if not sent[0].ok:
            raise FillError(f"Eightfold turned the resume down ({sent[0].status})")
        await sent[0].finished()
        # The name shows while the file is still going up; what Eightfold reads from the
        # resume goes into the boxes as it says the upload completed.
        with contextlib.suppress(PlaywrightError):
            await (
                page.locator(f"{_FORM} [role=status]")
                .filter(has_text=_COMPLETED)
                .first.wait_for(timeout=self.settle_ms)
            )
        await (
            self._attached(page, field)
            .filter(has_text=path.name)
            .first.wait_for(timeout=self.upload_timeout_ms)
        )
        return path.name

    async def _agree(self, page: Page) -> None:
        agree = page.locator(_AGREE)
        if not await agree.is_visible():
            return
        if await agree.evaluate(SUBMITS_JS):
            raise FillError("agreeing to the privacy notice would send the form")
        await agree.click()
        # Left open, the notice sits over the whole form and takes every click after it.
        await page.locator(_AGREE_DIALOG).wait_for(state="hidden", timeout=self.settle_ms)

    def _attached(self, page: Page, field: FormField) -> Locator:
        # The input empties once Eightfold has the file; its name shows in a list beside it.
        return page.locator(field.key).locator("xpath=..").locator("li [title]")

    async def _read_back(
        self, page: Page, field: FormField, current: str | list[str] | None
    ) -> str | list[str] | None:
        if field.kind == "file":
            shown = self._attached(page, field)
            if await shown.count():
                return clean(await shown.first.inner_text()) or None
        return await super()._read_back(page, field, current)

    async def upload_shown(self, page: Page, field: FormField, filename: str) -> bool:
        return await self._attached(page, field).filter(has_text=filename).count() > 0
