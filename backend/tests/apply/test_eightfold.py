# ruff: noqa: E501  (page markup, kept the way Eightfold writes it)
import asyncio
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from playwright.async_api import Page, Route

from teky.apply.adapters import EightfoldAdapter, adapter_for
from teky.apply.adapters.base import FillReport
from teky.apply.form import FormField
from teky.apply.sheet import Answer, Documents, FileRef
from tests.fakes import no_pause

pytestmark = pytest.mark.browser

APPLY = "https://acme.eightfold.ai/careers/apply?pid=1"
HOST = "acme.eightfold.ai"
UPLOAD_MS = 300

# Eightfold's dropdowns: an input that opens a listbox of buttons, drawn on click. The
# "dropdown-N" numbers depend on how many widgets the page drew first, hence the offset.
PAGE_SCRIPT = """
const AGREE = %(agree)s;
const NOTICE_MS = %(notice_ms)s;
// Clicks on options that never register, as Lockheed's first dropdown after a text box lost one.
let lost = %(lost)s;
const form = document.querySelector("#apply-form-container form");
const status = form.querySelector("[role=status]");
const lists = {
  Q_cust16: ["Yes", "No"],
  Q_cust22: ["United States", "Canada", "Other"],
};
document.querySelectorAll("[data-test-id] input[role=combobox]").forEach((input) => {
  const key = input.closest("[data-test-id]").id;
  input.addEventListener("click", () => {
    if (document.getElementById(input.getAttribute("aria-controls"))) return;
    const ul = document.createElement("ul");
    ul.id = input.getAttribute("aria-controls");
    ul.setAttribute("role", "listbox");
    lists[key].forEach((text) => {
      const li = document.createElement("li");
      li.setAttribute("role", "presentation");
      const b = document.createElement("button");
      b.type = "button";
      b.setAttribute("role", "option");
      b.title = text;
      b.textContent = text;
      b.addEventListener("click", () => {
        if (lost > 0) {
          lost -= 1;
          return;
        }
        input.value = text;
        input.setAttribute("aria-expanded", "false");
        ul.remove();
      });
      li.append(b);
      ul.append(li);
    });
    input.setAttribute("aria-expanded", "true");
    input.closest("[id^=dropdown-]").append(ul);
  });
  input.addEventListener("keydown", (e) => {
    if (e.key !== "Escape") return;
    document.getElementById(input.getAttribute("aria-controls"))?.remove();
    input.setAttribute("aria-expanded", "false");
  });
});

const file = form.querySelector("input[type=file]");
const upload = async () => {
  status.textContent = "Upload is in progress";
  const name = file.files[0].name;
  file.parentElement.insertAdjacentHTML("beforeend", `<ul><li><span title="${name}">${name}</span></li></ul>`);
  file.value = "";
  const sent = await fetch("/api/application/v2/resume_upload", { method: "POST", body: "resume" });
  if (!sent.ok) {
    status.textContent = "Upload failed";
    return;
  }
  // What Eightfold reads from the resume lands over whatever was typed.
  document.getElementById("Contact_Information_firstname").value = "Parsed";
  status.textContent = "File upload completed successfully";
};
file.addEventListener("change", () => {
  if (!AGREE) return upload();
  const dialog = document.createElement("div");
  dialog.setAttribute("role", "dialog");
  dialog.setAttribute("aria-modal", "true");
  dialog.style.cssText = "position:fixed;inset:0;z-index:99;background:white";
  dialog.innerHTML = '<p>Privacy notice</p><button type="button" aria-label="Close">x</button><button type="button" id="cancel">Cancel</button><button type="button" id="confirmUploadResume">I Agree</button>';
  dialog.querySelectorAll("button:not(#confirmUploadResume)").forEach((b) => b.addEventListener("click", () => { file.value = ""; dialog.remove(); }));
  dialog.querySelector("#confirmUploadResume").addEventListener("click", () => { dialog.remove(); upload(); });
  setTimeout(() => document.body.append(dialog), NOTICE_MS);
});
"""


def dropdown(key: str, question: str, number: int) -> str:
    return f"""<div><label id="{key}_label" for="{key}"><span>{question}</span></label>
<div id="{key}" data-test-id="{key}"><div id="dropdown-{number}reference"><div><div>
<input role="combobox" id="input-{number + 1}" aria-controls="list-{number - 1}" aria-expanded="false" aria-labelledby="{key}_label" type="text" placeholder="Select" value="">
</div></div></div></div></div>"""


def apply_page(*, offset: int = 12, agree: bool = True, lost: int = 0, notice_ms: int = 0) -> str:
    return f"""<html><body><div id="apply-form-container"><form onsubmit="return false">
<div><label for="Contact_Information_firstname">First Name</label>
<input type="text" id="Contact_Information_firstname" name="firstname" value=""></div>
<span><input type="file" accept=".pdf"><div>Drag &amp; drop file or <button type="button">Select file</button></div></span>
<div role="status" aria-live="assertive"></div>
{dropdown("Q_cust16", "Are you 16 years or older?", offset)}
{dropdown("Q_cust22", "Which country do you live in?", offset + 20)}
<label id="Q_17876_1_label" for="Q_17876_1" class="label-385LH required-3upJY"><span>Have you received a Bachelor's degree within 24 months?</span></label>
<div role="radiogroup" id="Q_17876_1" aria-labelledby="Q_17876_1_legend">
<div><input type="radio" id="Q_17876_1_yes" name="Q_17876_1" value="Yes"><label for="Q_17876_1_yes">Yes</label></div>
<div><input type="radio" id="Q_17876_1_no" name="Q_17876_1" value="No"><label for="Q_17876_1_no">No</label></div>
</div>
</form></div>
<script>{PAGE_SCRIPT % {"agree": "true" if agree else "false", "lost": lost, "notice_ms": notice_ms}}</script>
</body></html>"""


async def eightfold_site(
    page: Page, *, agree: bool = True, lost: int = 0, notice_ms: int = 0, upload_status: int = 200
) -> None:
    # Anything not mocked below is refused, so a test never reaches the real Eightfold.
    await page.route("**/*", lambda route: route.abort())

    async def apply(route: Route) -> None:
        offset = int(parse_qs(urlsplit(route.request.url).query).get("offset", ["12"])[0])
        await route.fulfill(
            content_type="text/html",
            body=apply_page(offset=offset, agree=agree, lost=lost, notice_ms=notice_ms),
        )

    async def resume_upload(route: Route) -> None:
        await asyncio.sleep(UPLOAD_MS / 1000)
        await route.fulfill(status=upload_status, content_type="application/json", body="{}")

    await page.route(lambda url: urlsplit(url).path == "/careers/apply", apply)
    await page.route(
        lambda url: urlsplit(url).path == "/api/application/v2/resume_upload", resume_upload
    )


def adapter() -> EightfoldAdapter:
    return EightfoldAdapter(pace=no_pause, settle_ms=1500, upload_timeout_ms=5000)


def answer(key: str, value: str | FileRef) -> Answer:
    return Answer(field_key=key, value=value, source="profile", confidence=0.95)


def by_label(report: FillReport) -> dict[str, tuple[str | list[str] | None, bool]]:
    return {f.label: (f.actual, f.ok) for f in report.fields}


@pytest.fixture
def resume(tmp_path: Path) -> Path:
    path = tmp_path / "resume.pdf"
    path.write_bytes(b"%PDF-1.4\n%%EOF\n")
    return path


def test_eightfold_careers_pages_get_the_eightfold_adapter() -> None:
    lockheed = "https://lockheedmartin.eightfold.ai/careers/apply?pid=996477235427&domain=lockheedmartin.com"
    assert isinstance(adapter_for(lockheed), EightfoldAdapter)
    assert not isinstance(adapter_for("https://eightfold.ai/"), EightfoldAdapter)
    assert not isinstance(
        adapter_for("https://job-boards.greenhouse.io/acme/jobs/4012345"), EightfoldAdapter
    )


async def test_field_keys_hold_across_loads_with_different_dropdown_numbers(page: Page) -> None:
    await eightfold_site(page)
    keys: list[list[str]] = []
    for offset in (12, 47):
        await page.goto(f"{APPLY}&offset={offset}")
        fields = await adapter().fields(page)
        keys.append([f.key for f in fields])
        assert (
            await page.locator("[id^=dropdown-]").first.get_attribute("id")
            == f"dropdown-{offset}reference"
        )

    assert keys[0] == keys[1]
    assert "#Q_cust16 input[role=combobox]" in keys[0]
    assert "#Q_cust22 input[role=combobox]" in keys[0]
    assert "#apply-form-container input[type=file]" in keys[0]


async def test_a_radio_group_is_labelled_with_its_question(page: Page) -> None:
    await eightfold_site(page)
    await page.goto(APPLY)

    fields = await adapter().fields(page)

    radio = next(f for f in fields if f.kind == "radio")
    assert radio.label == "Have you received a Bachelor's degree within 24 months?"
    assert radio.required


async def test_a_reread_label_with_an_emphasised_qualifier_stays_optional() -> None:
    class Rereads:
        async def evaluate(self, *_: object) -> list[dict[str, str | bool]]:
            return [{"label": "Links *if any*", "required": False}]

    field = FormField(key="#q", label="Links", kind="radio")
    (stable,) = await adapter()._stable(Rereads(), [field])  # type: ignore[arg-type]

    assert (stable.label, stable.required) == ("Links (if any)", False)


async def test_the_resume_dropdowns_and_name_all_land_with_the_privacy_notice(
    page: Page, resume: Path
) -> None:
    await eightfold_site(page)
    await page.goto(APPLY)
    eightfold = adapter()
    fields = await eightfold.fields(page)
    key = {f.label: f.key for f in fields}
    # The name comes before the resume in the list; the parse would wipe it if filled first.
    answers = [
        answer("#Contact_Information_firstname", "Maddox"),
        answer("#apply-form-container input[type=file]", FileRef(kind="resume", path=resume)),
        answer("#Q_cust16 input[role=combobox]", "Yes"),
        answer("#Q_cust22 input[role=combobox]", "Canada"),
    ]
    assert {a.field_key for a in answers} <= set(key.values())

    report = await eightfold.fill(page, answers, Documents(resume=resume), fields=fields)

    assert report.ok, report.mismatches
    assert by_label(report) == {
        "First Name": ("Maddox", True),
        next(f.label for f in fields if f.kind == "file"): ("resume.pdf", True),
        "Are you 16 years or older?": ("Yes", True),
        "Which country do you live in?": ("Canada", True),
    }
    assert await page.locator("#Contact_Information_firstname").input_value() == "Maddox"
    assert await page.locator("#Q_cust16 input").input_value() == "Yes"
    assert await page.locator("[role=dialog]").count() == 0


async def test_an_upload_with_no_privacy_notice_still_attaches(page: Page, resume: Path) -> None:
    await eightfold_site(page, agree=False)
    await page.goto(APPLY)
    eightfold = adapter()
    fields = await eightfold.fields(page)
    file_key = "#apply-form-container input[type=file]"

    report = await eightfold.fill(
        page,
        [answer(file_key, FileRef(kind="resume", path=resume))],
        Documents(resume=resume),
        fields=fields,
    )

    assert report.ok, report.mismatches
    assert [f.actual for f in report.fields] == ["resume.pdf"]
    assert await page.locator("[role=status]").inner_text() == "File upload completed successfully"


async def test_a_choice_whose_click_was_lost_is_picked_again(page: Page) -> None:
    await eightfold_site(page, lost=1)
    await page.goto(APPLY)
    eightfold = adapter()
    fields = await eightfold.fields(page)

    report = await eightfold.fill(
        page, [answer("#Q_cust16 input[role=combobox]", "Yes")], Documents(), fields=fields
    )

    assert report.ok, report.mismatches
    assert await page.locator("#Q_cust16 input").input_value() == "Yes"
    assert await page.locator("[role=listbox]").count() == 0


async def test_a_resume_eightfold_turns_down_is_reported_not_attached(
    page: Page, resume: Path
) -> None:
    # The name is listed as soon as the file is chosen, so that alone proves nothing.
    await eightfold_site(page, upload_status=500)
    await page.goto(APPLY)
    eightfold = adapter()
    fields = await eightfold.fields(page)
    file_key = "#apply-form-container input[type=file]"

    report = await eightfold.fill(
        page,
        [answer(file_key, FileRef(kind="resume", path=resume))],
        Documents(resume=resume),
        fields=fields,
    )

    assert not report.ok
    assert file_key in report.failed_uploads
    assert "500" in report.failed_uploads[file_key]


async def test_a_privacy_notice_that_comes_up_late_is_still_agreed_to(
    page: Page, resume: Path
) -> None:
    await eightfold_site(page, notice_ms=2500)
    await page.goto(APPLY)
    eightfold = adapter()
    fields = await eightfold.fields(page)

    report = await eightfold.fill(
        page,
        [
            answer("#apply-form-container input[type=file]", FileRef(kind="resume", path=resume)),
            answer("#Q_cust16 input[role=combobox]", "Yes"),
        ],
        Documents(resume=resume),
        fields=fields,
    )

    assert report.ok, report.mismatches
    assert await page.locator("[role=dialog]").count() == 0
