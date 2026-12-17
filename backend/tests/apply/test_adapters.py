import asyncio
import contextlib
import json
import re
import time
from collections.abc import Awaitable, Callable
from datetime import date, timedelta
from pathlib import Path
from typing import cast
from urllib.parse import urlsplit

import pytest
from playwright.async_api import Browser, Page, Route
from playwright.async_api import Error as PlaywrightError
from structlog.testing import capture_logs

from teky.apply import form
from teky.apply.adapters import (
    POSTING_CLOSED,
    WORKDAY_ACCOUNT,
    AshbyAdapter,
    EightfoldAdapter,
    FieldFill,
    FillReport,
    GenericAdapter,
    GreenhouseAdapter,
    LeverAdapter,
    WorkdayAdapter,
    adapter_for,
    workday,
)
from teky.apply.adapters.base import (
    CAPTCHA_AFTER_SUBMIT,
    CODE_REQUESTED,
    SERVER_ERROR,
    SITE_DOWN,
    FillError,
    StepError,
)
from teky.apply.adapters.boards import redirected_to_closed_board
from teky.apply.adapters.choices import same_value, scrolled_to
from teky.apply.adapters.generic import CLOSED_POSTING, SUCCESSFACTORS_SIGN_IN, _pick_place
from teky.apply.adapters.workday import NOT_AT_REVIEW
from teky.apply.adapters.workday_sign_in import _RESEND
from teky.apply.answers import (
    DraftAnswer,
    DraftAnswers,
    bank_answer,
    deterministic_answer,
    map_answers,
)
from teky.apply.answers.agreements import terms_box_answer, terms_read_ack_answer
from teky.apply.answers.questionnaire import BY_ID
from teky.apply.answers.source import FALLBACK_SOURCES, covered_pick, source_answer
from teky.apply.browser import ACTION_TIMEOUT_MS, application_session
from teky.apply.entries import entry_answer
from teky.apply.escalation import read_signals
from teky.apply.form import FormField, close_menus, extract_fields
from teky.apply.profile import BankAnswer, Profile
from teky.apply.sheet import Answer, Documents, FileRef, JobContext, Source
from teky.llm.fake import FakeLLM
from teky.resume.models import MasterResume
from tests.apply.mock_ats import CAPTURES, LOCAL, PAGES, MockATS
from tests.fakes import no_pause

LEVER_CARD = "cards[8f1e2d3c-0000-4000-8000-00000000c4d5]"
PDF_BYTES = b"%PDF-1.4 tailored resume"


@pytest.fixture
def documents(tmp_path: Path) -> Documents:
    resume = tmp_path / "Jordan_Rivera_Resume.pdf"
    resume.write_bytes(PDF_BYTES)
    return Documents(resume=resume)


def answer(key: str, value: str | list[str] | FileRef) -> Answer:
    return Answer(field_key=key, value=value, source="profile", confidence=0.95)


def resume_ref(documents: Documents) -> FileRef:
    assert documents.resume is not None
    return FileRef(kind="resume", path=documents.resume)


def keys(fields: list[FormField]) -> dict[str, str]:
    return {f.label: f.key for f in fields}


def outcome(report: FillReport) -> dict[str, tuple[str | list[str] | None, bool]]:
    return {f.field_key: (f.actual, f.ok) for f in report.fields}


@pytest.mark.parametrize(
    ("url", "name"),
    [
        ("https://job-boards.greenhouse.io/acme/jobs/4012345", "greenhouse"),
        ("https://boards.greenhouse.io/acme/jobs/4012345#app", "greenhouse"),
        ("https://jobs.lever.co/acme/8f1e2d3c", "lever"),
        ("https://jobs.eu.lever.co/acme/8f1e2d3c/apply", "lever"),
        ("https://jobs.ashbyhq.com/acme/5e6f7081", "ashby"),
        ("https://acme.wd5.myworkdayjobs.com/en-US/Careers/job/Engineer_R123", "workday"),
        ("https://careers.acme-robotics.com/jobs/platform-engineer", "generic"),
    ],
)
def test_the_adapter_follows_the_host(url: str, name: str) -> None:
    assert adapter_for(url).name == name


@pytest.mark.parametrize(
    ("adapter", "url", "expected"),
    [
        (
            LeverAdapter(),
            "https://jobs.lever.co/acme/8f1e2d3c?lever-source=careers",
            "https://jobs.lever.co/acme/8f1e2d3c/apply?lever-source=careers",
        ),
        (
            LeverAdapter(),
            "https://jobs.lever.co/acme/8f1e/apply/",
            "https://jobs.lever.co/acme/8f1e/apply",
        ),
        (
            AshbyAdapter(),
            "https://jobs.ashbyhq.com/acme/5e6f7081#overview",
            "https://jobs.ashbyhq.com/acme/5e6f7081/application",
        ),
        (LeverAdapter(), "http://127.0.0.1:8000/lever", "http://127.0.0.1:8000/lever"),
    ],
)
def test_application_urls(adapter: GenericAdapter, url: str, expected: str) -> None:
    assert adapter.application_url(url) == expected


def test_failed_uploads_are_only_file_fields() -> None:
    report = FillReport(
        fields=[
            FieldFill(field_key="#resume", label="Resume", kind="file", expected="r.pdf"),
            FieldFill(field_key="#name", label="Name", kind="text", expected="Jo", actual="J"),
            FieldFill(
                field_key="#cover", label="Cover", kind="file", expected="c.pdf", error="gone"
            ),
        ]
    )
    assert report.failed_uploads == {
        "#resume": "Resume: shows None, not 'r.pdf'",
        "#cover": "gone",
    }
    assert [f.field_key for f in report.mismatches] == ["#resume", "#name", "#cover"]


@pytest.mark.browser
async def test_greenhouse_fills_reads_back_and_submits(
    page: Page, ats: MockATS, documents: Documents
) -> None:
    adapter = GreenhouseAdapter(pace=no_pause)
    await adapter.open(page, ats.url("greenhouse"))
    fields = await adapter.fields(page)
    why = "I want to build the platform\nrobots ship on."
    answers = [
        answer("#first_name", "Jordan"),
        answer("#email", "jordan.rivera@example.com"),
        answer("#country", "United States +1"),
        answer("#candidate-location", "Columbus, OH"),
        answer("#resume", resume_ref(documents)),
        answer("#question_32541503", "Yes"),
        answer("#question_32541504", "No"),
        answer("#question_32541507", why),
        answer('input[type=checkbox][name="question_32541508[]"]', ["New York", "Remote (US)"]),
        answer("#gender", "Decline To Self Identify"),
    ]

    report = await adapter.fill(page, answers, documents, fields=fields)
    assert report.ok, report.mismatches
    assert outcome(report) == {
        "#first_name": ("Jordan", True),
        "#email": ("jordan.rivera@example.com", True),
        "#country": ("United States +1", True),
        "#candidate-location": ("Columbus, Ohio, United States", True),
        "#resume": ("Jordan_Rivera_Resume.pdf", True),
        "#question_32541503": ("Yes", True),
        "#question_32541504": ("No", True),
        "#question_32541507": (why, True),
        'input[type=checkbox][name="question_32541508[]"]': (["New York", "Remote (US)"], True),
        "#gender": ("Decline To Self Identify", True),
    }
    # A second pass finds everything already in place and leaves it that way.
    again = await adapter.fill(page, answers, documents, fields=fields)
    assert outcome(again) == outcome(report)

    assert await adapter.detect_blockers(page) == []
    result = await adapter.submit(page)
    assert result.confirmed
    assert result.url.endswith("/confirmation?board=greenhouse")
    assert result.confirmation_text is not None
    assert "Thank you for applying." in result.confirmation_text

    posted = ats.last("greenhouse")
    assert posted.value("first_name") == "Jordan"
    assert posted.value("email") == "jordan.rivera@example.com"
    assert posted.value("country") == "United States +1"
    assert posted.value("candidate-location") == "Columbus, Ohio, United States"
    assert posted.value("question_32541503") == "Yes"
    assert posted.value("question_32541504") == "No"
    assert posted.value("question_32541507") == why.replace("\n", "\r\n")
    assert posted.fields["question_32541508[]"] == ["1101", "1103"]
    assert posted.value("gender") == "Decline To Self Identify"
    assert posted.value("last_name") == ""
    assert posted.files["resume"].filename == "Jordan_Rivera_Resume.pdf"
    assert posted.files["resume"].data == PDF_BYTES
    assert "cover_letter" not in posted.files
    assert len(ats.submissions) == 1


@pytest.mark.browser
async def test_refilling_with_new_answers_replaces_the_old_ones(
    page: Page, ats: MockATS, documents: Documents
) -> None:
    adapter = GreenhouseAdapter(pace=no_pause)
    await adapter.open(page, ats.url("greenhouse"))
    fields = await adapter.fields(page)
    offices = 'input[type=checkbox][name="question_32541508[]"]'
    await adapter.fill(
        page,
        [answer(offices, ["New York", "Boston"]), answer("#gender", "Male")],
        documents,
        fields=fields,
    )
    report = await adapter.fill(
        page,
        [answer(offices, ["Remote (US)"]), answer("#gender", "Female")],
        documents,
        fields=fields,
    )
    assert outcome(report) == {offices: (["Remote (US)"], True), "#gender": ("Female", True)}


@pytest.mark.browser
async def test_greenhouse_open_survives_the_form_remounting_capture(
    page: Page, ats: MockATS
) -> None:
    adapter = GreenhouseAdapter(pace=no_pause)
    await adapter.open(page, ats.capture_pages("greenhouse-form-remounts")[0])
    assert await page.locator("#application-form").count() == 1


@pytest.mark.browser
async def test_greenhouse_reads_a_text_box_maxlength(page: Page, ats: MockATS) -> None:
    await page.goto(ats.capture_pages("greenhouse-text-maxlength")[0])
    fields = await GreenhouseAdapter(pace=no_pause, settle_ms=500).fields(page)
    limits = {f.key: f.max_length for f in fields}
    assert limits["#question_41117536"] == 255
    assert limits["#question_42160577"] is None
    assert limits["#why"] == 500
    # Browsers ignore maxlength on a number box.
    assert limits["#years"] is None


@pytest.mark.browser
async def test_greenhouse_select_description_capture(page: Page, ats: MockATS) -> None:
    await page.goto(ats.capture_pages("greenhouse-select-description")[0])
    fields = await GreenhouseAdapter(pace=no_pause, settle_ms=500).fields(page)
    by_key = {f.key: f for f in fields}
    states = by_key["#question_20270908004"]
    # react-select points describedby at its placeholder; the real description sits beside it.
    assert states.label.startswith("Are you currently located in, or open to relocating to")
    assert (states.help_text or "").startswith(
        "BILL is currently able to hire employees in the following states"
    )
    assert "Ohio" in (states.help_text or "")
    assert by_key["#first_name"].help_text is None
    assert by_key["#question_20270907004"].help_text is None


@pytest.mark.browser
async def test_greenhouse_location_opens_on_a_key_press_capture(
    page: Page, ats: MockATS, documents: Documents
) -> None:
    await page.goto(ats.capture_pages("greenhouse-location-city")[0])
    await page.evaluate(
        """() => {
            const shell = document.querySelector("#candidate-location").closest(".select-shell");
            shell.dataset.name = "candidate-location";
            shell.dataset.options = JSON.stringify([
                "Columbus, Ohio, United States",
                "Columbia, Missouri, United States",
            ]);
            shell.dataset.async = "";
            shell.dataset.opensOnKey = "";
            // The phone's country list was open when the page was saved; a real page hides it.
            document.querySelector("[aria-label='List of countries']").hidden = true;
        }"""
    )
    await page.add_script_tag(path=str(PAGES / "select.js"))
    adapter = GreenhouseAdapter(pace=no_pause, settle_ms=500)
    # What the real page read as: a combobox with no options to list until something is typed.
    location = FormField(
        key="#candidate-location", label="Location (City)", kind="combobox", required=True
    )
    report = await adapter.fill(
        page, [answer("#candidate-location", "Columbus, OH")], documents, fields=[location]
    )
    assert outcome(report) == {"#candidate-location": ("Columbus, Ohio, United States", True)}


async def _lazy_sms_opt_in(
    page: Page,
    ats: MockATS,
    documents: Documents,
    profile: Profile,
    *,
    rows: list[str],
    value: str,
    refilled: bool = False,
) -> FillReport:
    await page.goto(ats.capture_pages("greenhouse-sms-whatsapp-disclosure")[0])
    await page.evaluate(
        """(rows) => {
            const shell = document.querySelector("#question_13389721007").closest(".select-shell");
            shell.dataset.name = "question_13389721007";
            shell.dataset.options = JSON.stringify(rows);
        }""",
        rows,
    )
    await page.add_script_tag(path=str(PAGES / "select.js"))
    adapter = GreenhouseAdapter(pace=no_pause, settle_ms=500)
    (scanned,) = [f for f in await extract_fields(page) if f.key == "#question_13389721007"]
    assert scanned.kind == "combobox"
    # The real scan read no rows (the menu is empty until opened), though this mock lists them.
    opt_in = scanned.model_copy(update={"options": []})
    saved = BankAnswer(
        patterns=list(BY_ID["sms_opt_in"].patterns),
        answer=value,
        kind="choice",
        question="sms_opt_in",
    )
    sheet = await map_answers(
        [opt_in], profile.model_copy(update={"answer_bank": [saved]}), documents=documents
    )
    (picked,) = sheet.answers
    # A refill scans the page afresh, and this time the rows were read.
    return await adapter.fill(page, [picked], documents, fields=[scanned if refilled else opt_in])


@pytest.mark.browser
async def test_greenhouse_sms_whatsapp_opt_in_picks_a_saved_no_capture(
    page: Page, ats: MockATS, documents: Documents, profile: Profile
) -> None:
    report = await _lazy_sms_opt_in(page, ats, documents, profile, rows=["Yes", "No"], value="No")
    assert outcome(report) == {"#question_13389721007": ("No", True)}


@pytest.mark.browser
async def test_greenhouse_government_procurement_fills_a_saved_no_capture(
    page: Page, ats: MockATS, documents: Documents, profile: Profile
) -> None:
    await page.goto(ats.capture_pages("greenhouse-government-procurement")[0])
    await page.evaluate(
        """() => {
            const shell = document.querySelector("#question_13283200007").closest(".select-shell");
            shell.dataset.name = "question_13283200007";
            shell.dataset.options = JSON.stringify(["Yes", "No"]);
        }"""
    )
    await page.add_script_tag(path=str(PAGES / "select.js"))
    adapter = GreenhouseAdapter(pace=no_pause, settle_ms=500)
    (scanned,) = [f for f in await extract_fields(page) if f.key == "#question_13283200007"]
    assert scanned.kind == "combobox"
    lazy = scanned.model_copy(update={"options": []})
    saved = BankAnswer(
        patterns=[
            "Have you ever been employed by a federal, state or local government entity "
            "(e.g., Military, Civil Service, VA Hospital)?"
        ],
        answer="No",
        kind="yes_no",
    )
    sheet = await map_answers(
        [lazy], profile.model_copy(update={"answer_bank": [saved]}), documents=documents
    )
    (picked,) = sheet.answers
    report = await adapter.fill(page, [picked], documents, fields=[lazy])
    assert outcome(report) == {"#question_13283200007": ("No", True)}


# Typing "Yes" would leave only the Yes row, so the whole menu is read before anything is picked.
@pytest.mark.browser
async def test_greenhouse_sms_whatsapp_opt_in_stops_where_the_menu_offers_more_capture(
    page: Page, ats: MockATS, documents: Documents, profile: Profile
) -> None:
    rows = ["Yes", "No", "Only about this application"]
    report = await _lazy_sms_opt_in(page, ats, documents, profile, rows=rows, value="Yes")
    (fill,) = report.fields
    assert not fill.ok
    assert "other than just Yes and No" in (fill.error or "")
    assert await page.locator("input[name=question_13389721007]").input_value() == ""


@pytest.mark.browser
async def test_greenhouse_sms_whatsapp_opt_in_refill_stops_where_the_rows_read_offer_more_capture(
    page: Page, ats: MockATS, documents: Documents, profile: Profile
) -> None:
    rows = ["Yes", "No", "Maybe"]
    report = await _lazy_sms_opt_in(
        page, ats, documents, profile, rows=rows, value="No", refilled=True
    )
    (fill,) = report.fields
    assert not fill.ok
    assert "other than just Yes and No" in (fill.error or "")
    assert await page.locator("input[name=question_13389721007]").input_value() == ""


@pytest.mark.browser
@pytest.mark.parametrize(
    ("rows", "error"),
    [([], "couldn't be read"), (["Yes"], "other than just Yes and No")],
)
async def test_greenhouse_sms_whatsapp_opt_in_stops_unless_both_rows_are_seen_capture(
    *,
    page: Page,
    ats: MockATS,
    documents: Documents,
    profile: Profile,
    rows: list[str],
    error: str,
) -> None:
    report = await _lazy_sms_opt_in(page, ats, documents, profile, rows=rows, value="Yes")
    (fill,) = report.fields
    assert not fill.ok
    assert error in (fill.error or "")
    assert await page.locator("input[name=question_13389721007]").input_value() == ""


async def _lazy_privacy_ack(
    page: Page, ats: MockATS, documents: Documents, profile: Profile, *, rows: list[str]
) -> FillReport:
    await page.goto(ats.capture_pages("greenhouse-privacy-notice-ack")[0])
    await page.evaluate(
        """(rows) => {
            const shell = document.querySelector("#question_70490791").closest(".select-shell");
            shell.dataset.name = "question_70490791";
            shell.dataset.options = JSON.stringify(rows);
        }""",
        rows,
    )
    await page.add_script_tag(path=str(PAGES / "select.js"))
    adapter = GreenhouseAdapter(pace=no_pause, settle_ms=500)
    (scanned,) = [f for f in await extract_fields(page) if f.key == "#question_70490791"]
    assert scanned.kind == "combobox"
    # The real scan read no rows (the menu is empty until opened), though this mock lists them.
    ack = scanned.model_copy(update={"options": []})
    sheet = await map_answers(
        [ack],
        profile,
        documents=documents,
        job=JobContext(title="Engineer", company="Acme", description=""),
        tick_terms_boxes=True,
    )
    (picked,) = sheet.answers
    return await adapter.fill(page, [picked], documents, fields=[ack])


@pytest.mark.browser
async def test_greenhouse_privacy_ack_picks_its_only_row_capture(
    page: Page, ats: MockATS, documents: Documents, profile: Profile
) -> None:
    report = await _lazy_privacy_ack(page, ats, documents, profile, rows=["I Accept / I Agree"])
    assert outcome(report) == {"#question_70490791": ("I Accept / I Agree", True)}


@pytest.mark.browser
@pytest.mark.parametrize(
    "rows", [[], ["I Accept", "I Decline"], ["I Decline"], ["I Accept", "I Accept / I Agree"]]
)
async def test_greenhouse_privacy_ack_stops_unless_one_ack_row_capture(
    page: Page, ats: MockATS, documents: Documents, profile: Profile, rows: list[str]
) -> None:
    report = await _lazy_privacy_ack(page, ats, documents, profile, rows=rows)
    (fill,) = report.fields
    assert not fill.ok
    assert await page.locator("input[name=question_70490791]").input_value() == ""


async def _lazy_newsletter_opt_in(
    page: Page, ats: MockATS, documents: Documents, profile: Profile, *, rows: list[str]
) -> FillReport:
    await page.goto(ats.capture_pages("greenhouse-newsletter-optin-combobox")[0])
    await page.evaluate(
        """(rows) => {
            const shell = document.querySelector("#question_20238893004").closest(".select-shell");
            shell.dataset.name = "question_20238893004";
            shell.dataset.options = JSON.stringify(rows);
        }""",
        rows,
    )
    await page.add_script_tag(path=str(PAGES / "select.js"))
    adapter = GreenhouseAdapter(pace=no_pause, settle_ms=500)
    (scanned,) = [f for f in await extract_fields(page) if f.key == "#question_20238893004"]
    assert scanned.kind == "combobox"
    # The real scan read no rows (the menu is empty until opened), though this mock lists them.
    news = scanned.model_copy(update={"options": []})
    sheet = await map_answers(
        [news],
        profile,
        documents=documents,
        job=JobContext(title="Engineer", company="Acme", description=""),
    )
    (picked,) = sheet.answers
    return await adapter.fill(page, [picked], documents, fields=[news])


@pytest.mark.browser
async def test_greenhouse_newsletter_opt_in_picks_no_capture(
    page: Page, ats: MockATS, documents: Documents, profile: Profile
) -> None:
    report = await _lazy_newsletter_opt_in(page, ats, documents, profile, rows=["Yes", "No"])
    assert outcome(report) == {"#question_20238893004": ("No", True)}


@pytest.mark.browser
async def test_greenhouse_newsletter_opt_in_stops_where_the_menu_offers_more_capture(
    page: Page, ats: MockATS, documents: Documents, profile: Profile
) -> None:
    rows = ["Yes", "No", "Monthly only"]
    report = await _lazy_newsletter_opt_in(page, ats, documents, profile, rows=rows)
    (fill,) = report.fields
    assert not fill.ok
    assert "other than just Yes and No" in (fill.error or "")
    assert await page.locator("input[name=question_20238893004]").input_value() == ""


@pytest.mark.browser
async def test_greenhouse_location_picks_the_profiles_state_capture(
    page: Page, ats: MockATS, documents: Documents
) -> None:
    await page.goto(ats.capture_pages("greenhouse-location-state")[0])
    await page.evaluate(
        """() => {
            const shell = document.querySelector("#candidate-location").closest(".select-shell");
            shell.dataset.name = "candidate-location";
            shell.dataset.options = JSON.stringify([
                "Columbus, Georgia, United States",
                "Columbus, Ohio, United States",
                "Columbus, Indiana, United States",
                "Columbus, United States",
            ]);
            shell.dataset.async = "";
            shell.dataset.opensOnKey = "";
            // The phone's country list was open when the page was saved; a real page hides it.
            document.querySelector("[aria-label='List of countries']").hidden = true;
        }"""
    )
    await page.add_script_tag(path=str(PAGES / "select.js"))
    adapter = GreenhouseAdapter(pace=no_pause, settle_ms=500)
    location = FormField(
        key="#candidate-location", label="Location (City)", kind="combobox", required=True
    )
    report = await adapter.fill(
        page, [answer("#candidate-location", "Columbus, OH")], documents, fields=[location]
    )
    assert outcome(report) == {"#candidate-location": ("Columbus, Ohio, United States", True)}


@pytest.mark.browser
async def test_greenhouse_attestation_dropdown_is_not_answered_with_skills(
    page: Page, ats: MockATS, profile: Profile, master: MasterResume
) -> None:
    await page.goto(ats.capture_pages("greenhouse-attestation-skills")[0])
    await page.evaluate(
        """() => {
            const shell = document.querySelector("#question_38842965002").closest(".select-shell");
            shell.dataset.name = "question_38842965002";
            shell.dataset.options = JSON.stringify(["I Agree", "I Disagree"]);
        }"""
    )
    await page.add_script_tag(path=str(PAGES / "select.js"))
    adapter = GreenhouseAdapter(pace=no_pause, settle_ms=500)
    fields = await adapter.fields(page)
    attestation = next(f for f in fields if f.key == "#question_38842965002")
    assert attestation.options == ["I Agree", "I Disagree"]
    mapped = deterministic_answer(attestation, profile, master=master)
    assert not (isinstance(mapped, Answer) and isinstance(mapped.value, list))


@pytest.mark.browser
async def test_greenhouse_clearance_level_checkbox_group_answers_none(
    page: Page, ats: MockATS, profile: Profile, master: MasterResume, documents: Documents
) -> None:
    await page.goto(ats.capture_pages("greenhouse-clearance-level-checkbox")[0])
    adapter = GreenhouseAdapter(pace=no_pause, settle_ms=500)
    (level,) = [f for f in await adapter.fields(page) if "what level" in f.label]
    assert (level.kind, level.required) == ("checkbox", True)
    assert level.options == ["Secret", "Top Secret", "Top Secret/SCI", "TS/SCI Poly", "None"]

    auth = profile.work_authorization.model_copy(update={"clearance": "willing"})
    mapped = deterministic_answer(
        level, profile.model_copy(update={"work_authorization": auth}), master=master
    )
    assert isinstance(mapped, Answer)
    assert mapped.value == ["None"]

    report = await adapter.fill(page, [mapped], documents)
    assert report.ok, report.mismatches
    checked = await page.locator(level.key).evaluate_all("boxes => boxes.map(b => b.checked)")
    assert checked == [False, False, False, False, True]


async def _lazy_clearance_held(
    page: Page,
    ats: MockATS,
    documents: Documents,
    profile: Profile,
    master: MasterResume,
    *,
    rows: list[str],
) -> FillReport:
    await page.goto(ats.capture_pages("greenhouse-clearance-held-fraud-note")[0])
    await page.evaluate(
        """(rows) => {
            const shell = document.querySelector("#question_13396805007").closest(".select-shell");
            shell.dataset.name = "question_13396805007";
            shell.dataset.options = JSON.stringify(rows);
        }""",
        rows,
    )
    await page.add_script_tag(path=str(PAGES / "select.js"))
    adapter = GreenhouseAdapter(pace=no_pause, settle_ms=500)
    (scanned,) = [f for f in await extract_fields(page) if f.key == "#question_13396805007"]
    assert scanned.kind == "combobox"
    # The real scan read no rows (the menu is empty until opened), though this mock lists them.
    held = scanned.model_copy(update={"options": []})
    auth = profile.work_authorization.model_copy(update={"clearance": "none"})
    picked = deterministic_answer(
        held, profile.model_copy(update={"work_authorization": auth}), master=master
    )
    assert isinstance(picked, Answer)
    assert picked.value == "No"
    return await adapter.fill(page, [picked], documents, fields=[held])


@pytest.mark.browser
async def test_greenhouse_clearance_held_with_fraud_note_picks_no_capture(
    page: Page, ats: MockATS, documents: Documents, profile: Profile, master: MasterResume
) -> None:
    report = await _lazy_clearance_held(page, ats, documents, profile, master, rows=["Yes", "No"])
    assert outcome(report) == {"#question_13396805007": ("No", True)}


@pytest.mark.browser
async def test_greenhouse_clearance_held_stops_where_the_menu_offers_more_capture(
    page: Page, ats: MockATS, documents: Documents, profile: Profile, master: MasterResume
) -> None:
    rows = ["Yes", "No", "Interim Secret"]
    report = await _lazy_clearance_held(page, ats, documents, profile, master, rows=rows)
    (fill,) = report.fields
    assert not fill.ok
    assert "other than just Yes and No" in (fill.error or "")
    assert await page.locator("input[name=question_13396805007]").input_value() == ""


@pytest.mark.browser
async def test_greenhouse_whatsapp_optin_combobox_capture(
    page: Page, ats: MockATS, profile: Profile
) -> None:
    await page.goto(ats.capture_pages("greenhouse-whatsapp-optin-combobox")[0])
    await page.add_script_tag(path=str(PAGES / "select.js"))
    fields = await GenericAdapter(pace=no_pause, settle_ms=500).fields(page)
    optin = next(f for f in fields if f.key == "#question_67930281")
    assert optin.kind == "combobox"
    assert optin.options == ["Yes", "No"]
    saved = BankAnswer(
        patterns=list(BY_ID["sms_opt_in"].patterns),
        answer="No",
        kind="choice",
        question="sms_opt_in",
    )
    banked = profile.model_copy(update={"answer_bank": [saved]})
    sheet = await map_answers(
        [optin], banked, job=JobContext(title="Engineer", company="Acme", description="")
    )
    (answer,) = sheet.answers
    assert answer.value == "No"
    assert answer.source == "answer_bank"


@pytest.mark.browser
async def test_greenhouse_education_years_take_just_the_year(
    page: Page, ats: MockATS, profile: Profile, master: MasterResume, documents: Documents
) -> None:
    await page.goto(ats.capture_pages("greenhouse-education-dates")[0])
    adapter = GreenhouseAdapter(pace=no_pause, settle_ms=500)
    fields = await adapter.fields(page)
    wanted = [f for f in fields if f.key in ("#start-year--0", "#end-year--0")]
    # With an availability date set, the earliest-start rule would claim "Start date year".
    available = profile.model_copy(update={"earliest_start": date(2026, 6, 1)})
    answers = []
    for f in wanted:
        mapped = deterministic_answer(f, available, master=master)
        assert isinstance(mapped, Answer)
        answers.append(mapped)
    report = await adapter.fill(page, answers, documents, fields=wanted)
    assert outcome(report) == {
        "#start-year--0": ("2022", True),
        "#end-year--0": ("2026", True),
    }


@pytest.mark.browser
async def test_greenhouse_employment_years_take_just_the_year(
    page: Page, ats: MockATS, profile: Profile, master: MasterResume, documents: Documents
) -> None:
    await page.goto(ats.capture_pages("greenhouse-employment-dates")[0])
    adapter = GreenhouseAdapter(pace=no_pause, settle_ms=500)
    fields = await adapter.fields(page)
    wanted = [f for f in fields if f.key in ("#start-date-year-0", "#end-date-year-0")]
    available = profile.model_copy(update={"earliest_start": date(2026, 6, 1)})
    answers = []
    for f in wanted:
        mapped = deterministic_answer(f, available, master=master)
        assert isinstance(mapped, Answer)
        answers.append(mapped)
    report = await adapter.fill(page, answers, documents, fields=wanted)
    assert outcome(report) == {
        "#start-date-year-0": ("2025", True),
        "#end-date-year-0": ("2025", True),
    }


@pytest.mark.browser
async def test_greenhouse_school_past_the_first_page_is_typed_capture(
    page: Page, ats: MockATS, documents: Documents
) -> None:
    await page.goto(ats.capture_pages("greenhouse-school-search")[0])
    adapter = GreenhouseAdapter(pace=no_pause, settle_ms=500)
    fields = await adapter.fields(page)
    school = next(f for f in fields if f.key == "#school--0")
    assert "Northfield State University" not in school.options
    report = await adapter.fill(
        page, [answer("#school--0", "Northfield State University")], documents, fields=[school]
    )
    assert outcome(report) == {"#school--0": ("Northfield State University", True)}
    requests = await page.evaluate("window.__educationRequests")
    assert {"type": "school", "term": "Northfield State University", "page": 1} in requests


DEGREE_BOX = "#question_7_0_4_2_0_degree_--template---ts-control"
DISCIPLINE_BOX = "#question_7_0_4_2_0_discipline_--template---ts-control"


@pytest.mark.browser
async def test_generic_degree_search_types_the_level_alias_capture(
    page: Page, ats: MockATS, profile: Profile, master: MasterResume, documents: Documents
) -> None:
    await page.goto(ats.capture_pages("careers-greenhouse-degree-search")[0])
    adapter = GenericAdapter(pace=no_pause, settle_ms=500)
    fields = await adapter.fields(page)
    degree = next(f for f in fields if f.key == DEGREE_BOX)
    wanted = deterministic_answer(degree, profile, master=master)
    assert isinstance(wanted, Answer)
    report = await adapter.fill(page, [wanted], documents, fields=[degree])
    assert outcome(report) == {DEGREE_BOX: ("Bachelor's Degree", True)}
    requests = await page.evaluate("window.__educationRequests")
    assert {"type": "degree", "term": "Bachelor's Degree"} in requests
    # Filling again finds the alias already shown and searches nothing.
    again = await adapter.fill(page, [wanted], documents, fields=[degree])
    assert outcome(again) == {DEGREE_BOX: ("Bachelor's Degree", True)}
    assert await page.evaluate("window.__educationRequests.length") == len(requests)


@pytest.mark.browser
async def test_generic_tom_select_pick_reads_back_capture(
    page: Page, ats: MockATS, documents: Documents
) -> None:
    await page.goto(ats.capture_pages("careers-greenhouse-degree-search")[0])
    adapter = GenericAdapter(pace=no_pause, settle_ms=500)
    fields = await adapter.fields(page)
    discipline = next(f for f in fields if f.key == DISCIPLINE_BOX)
    report = await adapter.fill(
        page, [answer(DISCIPLINE_BOX, "Computer Science")], documents, fields=[discipline]
    )
    assert outcome(report) == {DISCIPLINE_BOX: ("Computer Science", True)}


@pytest.mark.browser
async def test_generic_tom_select_hidden_select_is_not_a_question_capture(
    page: Page, ats: MockATS, profile: Profile, master: MasterResume, documents: Documents
) -> None:
    await page.goto(ats.capture_pages("careers-greenhouse-degree-search")[0])
    adapter = GenericAdapter(pace=no_pause, settle_ms=500)
    fields = await adapter.fields(page)
    keys = {f.key for f in fields}
    for name in ("school_name", "degree", "discipline"):
        base = f"#question_7_0_4_2_0_{name}_--template--"
        assert base not in keys
        assert f"{base}-ts-control" in keys
    boxes = {f.key: f for f in fields if f.key.endswith("--template---ts-control")}
    assert len(boxes) == 3
    assert all(f.required for f in boxes.values())
    school = boxes["#question_7_0_4_2_0_school_name_--template---ts-control"]
    assert "School" in school.label
    assert "Start typing" not in school.label
    answers = [
        a
        for f in fields
        if isinstance(a := deterministic_answer(f, profile, master=master), Answer)
    ]
    report = await adapter.fill(page, answers, documents, fields=fields)
    assert report.fields
    assert [f.error for f in report.fields if not f.ok] == []


@pytest.mark.browser
async def test_generic_degree_search_without_a_matching_alias_stops_capture(
    page: Page, ats: MockATS, documents: Documents
) -> None:
    await page.goto(ats.capture_pages("careers-greenhouse-degree-search")[0])
    adapter = GenericAdapter(pace=no_pause, settle_ms=500)
    fields = await adapter.fields(page)
    degree = next(f for f in fields if f.key == DEGREE_BOX)
    # "Bachelor's" finds "Bachelor's Degree", which is not that spelling and is passed over.
    wanted = answer(DEGREE_BOX, "Certificate in Welding").model_copy(
        update={"aliases": ["Bachelor's", "BS"]}
    )
    report = await adapter.fill(page, [wanted], documents, fields=[degree])
    (filled,) = report.fields
    assert not filled.ok
    assert filled.error is not None
    assert "no suggestions for 'Certificate in Welding'" in filled.error
    assert await page.locator(".ts-control .item").count() == 0


@pytest.mark.browser
async def test_greenhouse_school_takes_only_a_known_name_capture(
    page: Page, ats: MockATS, documents: Documents
) -> None:
    await page.goto(ats.capture_pages("greenhouse-school-search")[0])
    adapter = GreenhouseAdapter(pace=no_pause, settle_ms=500)
    fields = await adapter.fields(page)
    school = next(f for f in fields if f.key == "#school--0")
    known = answer("#school--0", "Lakemont Institute of Technology").model_copy(
        update={"aliases": ["Lakemont Tech"]}
    )
    report = await adapter.fill(page, [known], documents, fields=[school])
    assert outcome(report) == {"#school--0": ("Lakemont Tech", True)}

    await page.goto(ats.capture_pages("greenhouse-school-search")[0])
    fields = await adapter.fields(page)
    school = next(f for f in fields if f.key == "#school--0")
    report = await adapter.fill(
        page, [answer("#school--0", "Northfield Institute")], documents, fields=[school]
    )
    (filled,) = report.fields
    assert not filled.ok
    assert filled.error is not None
    assert "isn't one of" in filled.error
    assert await page.locator(".select__single-value").count() == 0
    assert await page.locator(".select__menu").count() == 0


@pytest.mark.browser
async def test_greenhouse_school_skips_a_near_row_among_those_read_capture(
    page: Page, ats: MockATS, documents: Documents
) -> None:
    await page.goto(ats.capture_pages("greenhouse-school-search")[0])
    adapter = GreenhouseAdapter(pace=no_pause, settle_ms=500)
    fields = await adapter.fields(page)
    school = next(f for f in fields if f.key == "#school--0")
    near = school.model_copy(update={"options": [*school.options, "North Field State University"]})
    wanted = answer("#school--0", "Northfield State University").model_copy(
        update={"exact_name": True}
    )
    report = await adapter.fill(page, [wanted], documents, fields=[near])
    assert outcome(report) == {"#school--0": ("Northfield State University", True)}

    # Typed, "Northfield State" brings back only longer names: none is taken.
    await page.goto(ats.capture_pages("greenhouse-school-search")[0])
    fields = await adapter.fields(page)
    school = next(f for f in fields if f.key == "#school--0")
    short = answer("#school--0", "Northfield State").model_copy(update={"exact_name": True})
    report = await adapter.fill(page, [short], documents, fields=[school])
    (filled,) = report.fields
    assert not filled.ok
    assert await page.locator(".select__single-value").count() == 0
    assert await page.locator(".select__menu").count() == 0


@pytest.mark.browser
async def test_greenhouse_school_taken_by_its_alias_refills_exactly_capture(
    page: Page, ats: MockATS, documents: Documents
) -> None:
    await page.goto(ats.capture_pages("greenhouse-school-search")[0])
    adapter = GreenhouseAdapter(pace=no_pause, settle_ms=500)
    fields = await adapter.fields(page)
    school = next(f for f in fields if f.key == "#school--0")
    assert "Lakemont Tech" not in school.options
    # As review saved it: the list's own name, the resume's kept as the other name.
    reviewed = answer("#school--0", "Lakemont Tech").model_copy(
        update={"aliases": ["Lakemont Institute of Technology"], "exact_name": True}
    )
    report = await adapter.fill(page, [reviewed], documents, fields=[school], exact=True)
    assert outcome(report) == {"#school--0": ("Lakemont Tech", True)}


@pytest.mark.browser
async def test_greenhouse_major_typed_at_prepare_refills_exactly_capture(
    page: Page, ats: MockATS, documents: Documents
) -> None:
    async def first_page() -> FormField:
        await page.goto(ats.capture_pages("greenhouse-school-search")[0])
        fields = await adapter.fields(page)
        major = next(f for f in fields if f.key == "#discipline--0")
        # The real list's first page ends at "General ...".
        cut = major.options[: major.options.index("General Communications") + 1]
        return major.model_copy(update={"options": cut})

    adapter = GreenhouseAdapter(pace=no_pause, settle_ms=500)
    major = await first_page()
    report = await adapter.fill(
        page, [answer("#discipline--0", "Mathematics")], documents, fields=[major]
    )
    assert outcome(report) == {"#discipline--0": ("Mathematics", True)}

    major = await first_page()
    report = await adapter.fill(
        page, [answer("#discipline--0", "Mathematics")], documents, fields=[major], exact=True
    )
    assert outcome(report) == {"#discipline--0": ("Mathematics", True)}


def _studied(
    profile: Profile, master: MasterResume, school: str, degree: str
) -> tuple[Profile, MasterResume]:
    edu = master.education[0].model_copy(update={"school": school, "degree": degree})
    return (
        profile.model_copy(update={"education": None, "school_other_names": {}}),
        master.model_copy(update={"education": [edu]}),
    )


@pytest.mark.browser
async def test_greenhouse_business_school_and_concentration_as_the_list_names_them_capture(
    page: Page, ats: MockATS, documents: Documents, profile: Profile, master: MasterResume
) -> None:
    # The list has neither the resume's names nor the saved short name, which brings back
    # only a different school: the university, as the list writes it, and the degree's field.
    school = "University at Wexley, School of Business"
    mine, wexley = _studied(
        profile, master, school, "Bachelor of Science in International Relations — Governance"
    )
    mine = mine.model_copy(update={"school_other_names": {school: ["SUNY Wexley"]}})
    # The real browser's: the resume's name alone takes about five seconds to type.
    page.set_default_timeout(ACTION_TIMEOUT_MS)
    await page.goto(ats.capture_pages("greenhouse-school-search")[0])
    adapter = GreenhouseAdapter(pace=no_pause, settle_ms=500)
    fields = await adapter.fields(page)
    wanted = [f for f in fields if f.key in ("#school--0", "#discipline--0")]
    answers = []
    for f in wanted:
        mapped = deterministic_answer(f, mine, master=wexley)
        assert isinstance(mapped, Answer)
        answers.append(mapped)
    report = await adapter.fill(page, answers, documents, fields=wanted)
    assert outcome(report) == {
        "#school--0": ("University at Wexley - SUNY", True),
        "#discipline--0": ("International Relations", True),
    }
    requests = await page.evaluate("window.__educationRequests")
    assert {"type": "school", "term": "University at Wexley", "page": 1} in requests


@pytest.mark.browser
async def test_greenhouse_discipline_past_the_rows_read_is_typed_as_its_field_capture(
    page: Page, ats: MockATS, documents: Documents, profile: Profile, master: MasterResume
) -> None:
    mine, stats = _studied(
        profile, master, "Lakemont Tech", "Bachelor of Science in Statistics — Data Science"
    )
    await page.goto(ats.capture_pages("greenhouse-school-search")[0])
    adapter = GreenhouseAdapter(pace=no_pause, settle_ms=500)
    fields = await adapter.fields(page)
    major = next(f for f in fields if f.key == "#discipline--0")
    # The real list's first page ends at "General ...".
    cut = major.options[: major.options.index("General Communications") + 1]
    major = major.model_copy(update={"options": cut})
    mapped = deterministic_answer(major, mine, master=stats)
    assert isinstance(mapped, Answer)
    report = await adapter.fill(page, [mapped], documents, fields=[major])
    assert outcome(report) == {"#discipline--0": ("Statistics", True)}


@pytest.mark.browser
async def test_a_missed_button_menu_is_not_typed_into_and_is_closed(
    page: Page, documents: Documents
) -> None:
    await page.set_content(
        "<label for=pet>Pet</label><button id=pet type=button aria-haspopup=listbox>Select</button>"
        "<script>document.getElementById('pet').addEventListener('click', () => {"
        "  if (document.querySelector('[role=listbox]')) return;"
        "  const list = document.createElement('div'); list.setAttribute('role', 'listbox');"
        "  list.innerHTML = '<div role=option>Cat</div><div role=option>Dog</div>';"
        "  document.body.appendChild(list); });"
        "document.addEventListener('keydown', (e) => {"
        "  if (e.key === 'Escape') document.querySelector('[role=listbox]')?.remove(); });"
        "</script>"
    )
    pet = FormField(key="#pet", label="Pet", kind="combobox", options=["Cat", "Dog"])
    adapter = GenericAdapter(pace=no_pause, settle_ms=300)
    report = await adapter.fill(page, [answer("#pet", "Fish")], documents, fields=[pet])
    (filled,) = report.fields
    assert not filled.ok
    assert filled.error is not None
    assert "isn't one of" in filled.error
    assert await page.locator("[role=listbox]").count() == 0


def test_pick_place_spells_out_the_state_but_never_guesses_it() -> None:
    columbus = ["Columbus, Georgia", "Columbus, Ohio", "Columbus, Indiana"]
    assert _pick_place(columbus, "Columbus, OH", "Columbus") == "Columbus, Ohio"
    # Kansas is one letter off Arkansas; a wrong state is worse than a stop for a person.
    fort_smith = ["Fort Smith, Kansas", "Fort Smith, Oklahoma"]
    assert _pick_place(fort_smith, "Fort Smith, AR", "Fort Smith") is None
    charlotte = ["Charlotte, South Carolina", "Charlotte, Michigan"]
    assert _pick_place(charlotte, "Charlotte, NC", "Charlotte") is None
    assert _pick_place(["London, United Kingdom"], "London, UK", "London") == (
        "London, United Kingdom"
    )
    assert _pick_place(["Austin"], "Austin", "Austin") == "Austin"


@pytest.mark.browser
async def test_fill_reports_what_did_not_stick(
    page: Page, ats: MockATS, documents: Documents
) -> None:
    adapter = GreenhouseAdapter(pace=no_pause, settle_ms=500)
    await adapter.open(page, ats.url("greenhouse"))
    too_long = "x" * 300
    report = await adapter.fill(
        page,
        [
            answer("#first_name", too_long),
            answer("#gender", "Prefer to describe"),
            answer("#candidate-location", "Reykjavik, Iceland"),
            answer("#cover_letter", FileRef(kind="cover_letter", path=Path("/nope/cover.pdf"))),
            answer("#nickname", "Jordy"),
            answer("#last_name", "Rivera"),
        ],
        documents,
    )
    by_key = {f.field_key: f for f in report.fields}
    # maxlength=255 cuts the text short, and the read-back catches it.
    assert by_key["#first_name"].actual == "x" * 255
    assert not by_key["#first_name"].ok
    assert by_key["#gender"].error is not None
    assert "isn't one of" in by_key["#gender"].error
    assert by_key["#candidate-location"].error == "no suggestions for 'Reykjavik'"
    assert not by_key["#cover_letter"].ok
    assert by_key["#cover_letter"].error is not None
    assert "/nope/cover.pdf" in by_key["#cover_letter"].error
    assert by_key["#nickname"].error == "the field isn't on the page"
    assert by_key["#last_name"].ok
    assert list(report.failed_uploads) == ["#cover_letter"]
    assert sorted(f.field_key for f in report.mismatches) == sorted(
        ["#first_name", "#gender", "#candidate-location", "#cover_letter", "#nickname"]
    )


@pytest.mark.browser
async def test_lever_fills_reads_back_and_submits(
    page: Page, ats: MockATS, documents: Documents
) -> None:
    adapter = LeverAdapter(pace=no_pause)
    await adapter.open(page, ats.url("lever"))
    answers = [
        answer("#resume-upload-input", resume_ref(documents)),
        answer('input[name="name"]', "Jordan Rivera"),
        answer('input[name="email"]', "jordan.rivera@example.com"),
        answer('input[name="urls[GitHub]"]', "https://github.com/jordan-rivera-example"),
        answer('input[type=radio][name^="cards["][name$="][field0]"]', "Yes"),
        answer('input[type=checkbox][name^="cards["][name$="][field1]"]', ["Go", "Python"]),
        answer('select[name^="cards["][name$="][field4]"]', "Company careers page"),
        answer('select[name="eeo[gender]"]', "Decline to self-identify"),
    ]

    report = await adapter.fill(page, answers, documents)
    assert report.ok, report.mismatches
    assert {k: v for k, (v, _) in outcome(report).items()} == {
        "#resume-upload-input": "Jordan_Rivera_Resume.pdf",
        'input[name="name"]': "Jordan Rivera",
        'input[name="email"]': "jordan.rivera@example.com",
        'input[name="urls[GitHub]"]': "https://github.com/jordan-rivera-example",
        'input[type=radio][name^="cards["][name$="][field0]"]': "Yes",
        'input[type=checkbox][name^="cards["][name$="][field1]"]': ["Go", "Python"],
        'select[name^="cards["][name$="][field4]"]': "Company careers page",
        'select[name="eeo[gender]"]': "Decline to self-identify",
    }
    assert await page.locator(".filename").inner_text() == "Jordan_Rivera_Resume.pdf"
    # The invisible hCaptcha on Lever's form isn't something a person has to solve.
    assert await adapter.detect_blockers(page) == []

    result = await adapter.submit(page)
    assert result.confirmed
    posted = ats.last("lever")
    assert posted.value("name") == "Jordan Rivera"
    assert posted.value("email") == "jordan.rivera@example.com"
    assert posted.value("urls[GitHub]") == "https://github.com/jordan-rivera-example"
    assert posted.value(f"{LEVER_CARD}[field0]") == "Yes"
    assert posted.fields[f"{LEVER_CARD}[field1]"] == ["Go", "Python"]
    assert posted.value(f"{LEVER_CARD}[field4]") == "Company careers page"
    assert posted.value("eeo[gender]") == "Decline to self-identify"
    assert posted.value("eeo[race]") == ""
    assert posted.files["resume"].filename == "Jordan_Rivera_Resume.pdf"
    assert posted.files["resume"].content_type == "application/pdf"


@pytest.mark.browser
async def test_lever_picks_the_location_from_its_suggestions(page: Page, ats: MockATS) -> None:
    adapter = LeverAdapter(pace=no_pause)
    await adapter.open(page, ats.url("lever"))
    answers = [
        answer("#location-input", "Columbus, OH"),
        answer('input[name="org"]', "Acme Widgets"),
    ]

    report = await adapter.fill(page, answers, Documents())
    assert report.ok, report.mismatches
    assert outcome(report)["#location-input"] == ("Columbus, OH, USA", True)
    # Filling again leaves the choice alone.
    assert (await adapter.fill(page, answers, Documents())).ok
    assert await page.locator("#location-input").input_value() == "Columbus, OH, USA"

    await adapter.submit(page)
    posted = ats.last("lever")
    assert posted.value("location") == "Columbus, OH, USA"
    assert posted.value("selectedLocation") == '{"name":"Columbus, OH, USA"}'


@pytest.mark.browser
async def test_lever_source_radio_takes_the_first_step_of_a_saved_path(
    page: Page, ats: MockATS
) -> None:
    await page.goto(ats.capture_pages("lever-source-radio-path")[0])
    found = next(f for f in await extract_fields(page) if "How did you hear" in f.label)
    picked = source_answer(found, None, "Job Boards > Internet - Job Boards/Search Engines")
    assert picked is not None

    report = await LeverAdapter(pace=no_pause).fill(page, [picked], Documents())
    assert outcome(report)[found.key] == ("Job Board", True)
    assert await page.locator('input[value="Job Board"]').is_checked()


@pytest.mark.browser
# Lever writes the resume's city itself; one in another state must not pass for the answer.
@pytest.mark.parametrize(
    "resume_city", ["Austin, TX, USA", "Columbus, GA, USA", "Columbus, OH, USA"]
)
async def test_lever_waits_for_its_resume_read_before_the_location_capture(
    page: Page, ats: MockATS, documents: Documents, resume_city: str
) -> None:
    await page.goto(ats.capture_pages("lever-resume-parse-location")[0])
    await page.add_script_tag(path=str(PAGES / "lever.js"))
    await page.evaluate("city => { window.resumeCity = city; }", resume_city)
    adapter = LeverAdapter(pace=no_pause)
    answers = [
        answer("#resume-upload-input", resume_ref(documents)),
        answer("#location-input", "Columbus, OH"),
    ]

    report = await adapter.fill(page, answers, documents)
    assert outcome(report)["#location-input"] == ("Columbus, OH, USA", True)
    assert await page.locator("#selected-location").input_value() == '{"name":"Columbus, OH, USA"}'


@pytest.mark.browser
async def test_lever_goes_on_when_its_resume_read_never_finishes(
    page: Page, ats: MockATS, documents: Documents, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("teky.apply.adapters.boards._RESUME_READ_MS", 300)
    await page.goto(ats.capture_pages("lever-resume-parse-location")[0])
    await page.evaluate(
        """() => {
            const input = document.querySelector("#resume-upload-input");
            input.addEventListener("change", () => {
                input.closest("label").querySelector(".filename").textContent = input.files[0].name;
                document.querySelector(".resume-upload-working").style.display = "inline";
            });
        }"""
    )
    adapter = LeverAdapter(pace=no_pause)
    with capture_logs() as logs:
        report = await adapter.fill(
            page, [answer("#resume-upload-input", resume_ref(documents))], documents
        )
    assert report.ok, report.mismatches
    assert any(entry["event"] == "apply.lever_resume_read_slow" for entry in logs)
    assert await page.locator(".resume-upload-working").is_visible()


@pytest.mark.browser
async def test_lever_says_when_no_location_is_found(page: Page, ats: MockATS) -> None:
    adapter = LeverAdapter(pace=no_pause)
    await adapter.open(page, ats.url("lever"))
    report = await adapter.fill(page, [answer("#location-input", "Springfield, IL")], Documents())
    [location] = report.mismatches
    assert location.field_key == "#location-input"
    assert location.error == "Lever found no location for 'Springfield'"


@pytest.mark.browser
async def test_lever_waits_for_its_own_search_over_one_left_open(page: Page, ats: MockATS) -> None:
    adapter = LeverAdapter(pace=no_pause)
    await adapter.open(page, ats.url("lever"))
    box = page.locator("#location-input")
    await box.press_sequentially("Springfield")
    await page.locator(".dropdown-no-results").wait_for()

    report = await adapter.fill(page, [answer("#location-input", "Columbus, OH")], Documents())
    assert report.ok, report.mismatches
    assert await box.input_value() == "Columbus, OH, USA"


@pytest.mark.browser
async def test_lever_waits_out_a_slow_location_search(page: Page, ats: MockATS) -> None:
    # Lever's search has answered after 6-11 s; giving up sooner and blurring empties the box.
    adapter = LeverAdapter(pace=no_pause, settle_ms=300)
    await adapter.open(page, ats.url("lever"))
    await page.evaluate("() => { window.searchDelay = 1500; }")

    report = await adapter.fill(page, [answer("#location-input", "Columbus, OH")], Documents())
    assert report.ok, report.mismatches
    assert await page.locator("#location-input").input_value() == "Columbus, OH, USA"


@pytest.mark.browser
async def test_lever_notices_when_the_page_does_not_show_the_file(
    page: Page, ats: MockATS, documents: Documents
) -> None:
    adapter = LeverAdapter(pace=no_pause, settle_ms=500)
    await adapter.open(page, ats.url("lever"))
    # As if Lever's upload had failed: the input holds the file, the page never says so.
    await page.evaluate(
        "document.querySelector('.application-file-input')"
        ".replaceWith(document.querySelector('.application-file-input').cloneNode())"
    )
    report = await adapter.fill(
        page, [answer("#resume-upload-input", resume_ref(documents))], documents
    )
    assert report.failed_uploads == {
        "#resume-upload-input": "the page doesn't show Jordan_Rivera_Resume.pdf as attached"
    }


@pytest.mark.browser
async def test_ashby_fills_reads_back_and_submits(
    page: Page, ats: MockATS, documents: Documents
) -> None:
    adapter = AshbyAdapter(pace=no_pause)
    await adapter.open(page, ats.url("ashby"))
    fields = await adapter.fields(page)
    key = keys(fields)
    consent = (
        "I agree to Acme Robotics processing my personal data as described in the privacy notice."
    )
    answers = [
        answer(key["Name"], "Jordan Rivera"),
        answer(key["Email"], "jordan.rivera@example.com"),
        answer(key["Resume"], resume_ref(documents)),
        answer(key["Are you legally authorized to work in the United States?"], "Yes"),
        answer(
            key[
                "Will you now or in the future require visa sponsorship to work in the United "
                "States?"
            ],
            "No",
        ),
        answer(key["Which team are you most interested in?"], "Developer Experience"),
        answer(key["Gender"], "Decline to self-identify"),
        answer(key["Veteran Status"], "I am not a protected veteran"),
        answer(key[consent], consent),
    ]

    report = await adapter.fill(page, answers, documents, fields=fields)
    assert report.ok, report.mismatches
    assert [f.actual for f in report.fields] == [
        "Jordan Rivera",
        "jordan.rivera@example.com",
        "Jordan_Rivera_Resume.pdf",
        "Yes",
        "No",
        "Developer Experience",
        "Decline to self-identify",
        "I am not a protected veteran",
        [consent],
    ]
    again = await adapter.fill(page, answers, documents, fields=fields)
    assert [f.actual for f in again.fields] == [f.actual for f in report.fields]

    result = await adapter.submit(page)
    assert result.confirmed
    posted = ats.last("ashby")
    assert posted.value("_systemfield_name") == "Jordan Rivera"
    assert posted.value("_systemfield_email") == "jordan.rivera@example.com"
    assert posted.value("2b3c4d5e-2222-4c2e-9e8f-5d6a7b8c9d03") == "Yes"
    assert posted.value("3c4d5e6f-3333-4c2e-9e8f-5d6a7b8c9d04") == "No"
    assert posted.value("5e6f7081-5555-4c2e-9e8f-5d6a7b8c9d06") == "Developer Experience"
    assert posted.value("eeo_gender") == "Decline to self-identify"
    assert posted.value("eeo_veteran") == "I am not a protected veteran"
    assert posted.value("privacy_consent") == "yes"
    assert posted.files["_systemfield_resume"].filename == "Jordan_Rivera_Resume.pdf"
    assert posted.files["_systemfield_resume"].data == PDF_BYTES


@pytest.mark.browser
async def test_greenhouse_from_mapped_answers_to_submission(
    page: Page, ats: MockATS, profile: Profile, master: MasterResume, documents: Documents
) -> None:
    adapter = GreenhouseAdapter(pace=no_pause)
    await adapter.open(page, ats.url("greenhouse"))
    fields = await adapter.fields(page)
    sheet = await map_answers(
        fields,
        profile,
        master=master,
        documents=documents,
        job=JobContext(
            title="Software Engineer, Platform", company="Acme Robotics", description=""
        ),
    )

    report = await adapter.fill(page, sheet.answers, documents, fields=fields)
    assert report.ok, report.mismatches
    assert (await adapter.submit(page)).confirmed
    posted = ats.last("greenhouse")
    assert posted.value("first_name") == "Jordan"
    assert posted.value("last_name") == "Rivera"
    assert posted.value("preferred_name") == "Jordy"
    assert posted.value("phone") == "(555) 014-2290"
    assert posted.value("candidate-location") == "Columbus, Ohio, United States"
    assert posted.value("question_32541504") == "No"
    assert posted.value("veteran_status") == "I am not a protected veteran"
    assert posted.files["resume"].data == PDF_BYTES


@pytest.mark.browser
@pytest.mark.parametrize(
    ("name", "adapter", "blockers"),
    [
        ("greenhouse_captcha", GreenhouseAdapter(), ["recaptcha challenge"]),
        ("login_wall", GenericAdapter(), [WORKDAY_ACCOUNT]),
        ("login_wall_careers", GenericAdapter(), ["the form wants a login or a new account"]),
        ("ashby", AshbyAdapter(), []),
        ("confirmation", GenericAdapter(), []),
    ],
)
async def test_blockers(
    page: Page, ats: MockATS, name: str, adapter: GenericAdapter, blockers: list[str]
) -> None:
    await page.goto(ats.url(name))
    assert await adapter.detect_blockers(page) == blockers


SF_JOB = Path(__file__).parents[1] / "fixtures/ats/successfactors/ornl-detail.html"


async def _employer_page(page: Page, body: str) -> None:
    async def own(route: Route) -> None:
        await route.fulfill(content_type="text/html", body=body)

    await page.route("**/*", lambda route: route.abort())
    await page.route("https://careers.example-lab.org/**", own)
    await page.goto("https://careers.example-lab.org/job/Oak-Ridge-Analyst/1413663100/")


@pytest.mark.browser
async def test_a_successfactors_career_site_with_no_form_names_its_sign_in(page: Page) -> None:
    # Career Site Builder pages on an employer's own domain show the posting; Apply leads to
    # SuccessFactors's candidate sign-in, so "found no form" would send someone hunting a bug.
    await _employer_page(page, SF_JOB.read_text())
    assert await GenericAdapter().detect_blockers(page) == [SUCCESSFACTORS_SIGN_IN]


@pytest.mark.browser
async def test_a_form_on_a_successfactors_career_site_is_not_called_a_sign_in(page: Page) -> None:
    body = SF_JOB.read_text().replace(
        "</body>",
        '<form><label for="q">Why this role?</label><textarea id="q"></textarea></form></body>',
    )
    await _employer_page(page, body)
    assert await GenericAdapter().detect_blockers(page) == []


@pytest.mark.browser
@pytest.mark.parametrize(
    ("name", "blockers"),
    [
        ("cloudflare-challenge", ["turnstile challenge"]),
        ("datadome-block", ["datadome challenge"]),
    ],
)
async def test_bot_check_pages_are_a_captcha_stop(
    page: Page, ats: MockATS, name: str, blockers: list[str]
) -> None:
    await page.goto(ats.capture_pages(name)[0])
    await page.wait_for_load_state("load")
    assert await GenericAdapter().detect_blockers(page) == blockers


@pytest.mark.browser
async def test_workday_field_of_study_is_a_select_input_whose_popup_holds_only_categories(
    page: Page,
    ats: MockATS,
) -> None:
    await page.goto(ats.capture_pages("workday-field-of-study-categories")[0])
    fields = {f.key: f for f in await extract_fields(page)}
    study, degree = fields["#education-48--fieldOfStudy"], fields["#education-48--degree"]
    assert study.options == ["Partial List (First 500 Entries)", "All"]
    selects = page.locator("[data-uxi-widget-type=selectinput]")
    assert await selects.and_(page.locator(study.key)).count() == 1
    assert await selects.and_(page.locator(degree.key)).count() == 0
    school = fields["#education-48--school"]
    assert await selects.and_(page.locator(school.key)).count() == 1


@pytest.mark.browser
async def test_workday_category_rows_carry_the_side_charm_on_a_child(
    page: Page, ats: MockATS
) -> None:
    await page.goto(ats.capture_pages("workday-field-of-study-categories")[0])
    rows = page.locator("[role=listbox]")
    assert await rows.locator(workday._SIDE_CHARM).count() == 2


@pytest.mark.browser
async def test_workday_field_of_study_on_a_flat_list_is_a_select_input(
    page: Page, ats: MockATS
) -> None:
    await page.goto(ats.capture_pages("workday-field-of-study-flat-list")[0])
    study = page.locator("#education-4--fieldOfStudy")
    assert await study.and_(page.locator("[data-uxi-widget-type=selectinput]")).count() == 1


@pytest.mark.browser
async def test_a_workday_popup_deaf_to_escape_is_clicked_away_from_inside_main_content(
    page: Page, ats: MockATS
) -> None:
    await page.goto(ats.capture_pages("workday-language-under-open-popup")[0])
    # The capture has no scripts, so stand in for Workday's click-outside-close.
    await page.evaluate(
        """() => document.addEventListener("mousedown", (e) => {
          const open = [...document.querySelectorAll("[data-behavior-click-outside-close]")].pop();
          if (open && !open.contains(e.target)) open.remove();
        })"""
    )
    await page.locator("#education-45--fieldOfStudy").scroll_into_view_if_needed()
    await close_menus(page, 2000)
    assert await page.locator(form._POPUP).count() == 0
    assert not await page.locator("#language-46--language").evaluate(form._COVERED_JS)


SAVED_SOURCE = "Job Boards > Internet - Job Boards/Search Engines"


async def _fill_covered_source(
    page: Page,
    ats: MockATS,
    *,
    exact: bool = False,
    pill: str | None = None,
    saved: str = SAVED_SOURCE,
    by: Source = "profile",
) -> FieldFill:
    await page.goto(ats.capture_pages("workday-source-already-chosen")[0])
    adapter = WorkdayAdapter(pace=no_pause, page_timeout_ms=2_000)
    fields = await adapter.fields(page)
    source = next(f for f in fields if f.key.endswith("#source--source"))
    assert (source.options, source.current_value) == ([], ["Indeed"])
    if pill:
        await page.evaluate(
            """pill => document
                .querySelectorAll('[aria-label^="Indeed,"], [data-automation-label="Indeed"]')
                .forEach(e => {
                    if (e.hasAttribute('aria-label'))
                        e.setAttribute('aria-label', `${pill}, press delete to clear value.`);
                    else {
                        e.setAttribute('data-automation-label', pill);
                        e.textContent = pill;
                    }
                })""",
            pill,
        )
    report = await adapter.fill(
        page,
        [Answer(field_key=source.key, value=saved, source=by, confidence=0.95)],
        Documents(),
        fields=fields,
        exact=exact,
    )
    return next(f for f in report.fields if f.field_key == source.key)


@pytest.mark.browser
async def test_workday_keeps_the_source_pill_the_source_rule_picked_on_an_earlier_run(
    page: Page, ats: MockATS
) -> None:
    filled = await _fill_covered_source(page, ats)
    assert filled.ok, filled.error
    assert (filled.expected, filled.actual) == ("Indeed", ["Indeed"])


@pytest.mark.browser
async def test_an_exact_refill_does_not_accept_a_different_source_pill(
    page: Page, ats: MockATS
) -> None:
    _not_kept(await _fill_covered_source(page, ats, exact=True))


def _not_kept(filled: FieldFill) -> None:
    assert not filled.ok
    assert "no suggestions" in (filled.error or "")


@pytest.mark.browser
@pytest.mark.parametrize("pill", ["LinkedIn Social Post", "Other social media channel"])
async def test_workday_keeps_a_source_pill_the_rule_picks_by_its_wording(
    page: Page, ats: MockATS, pill: str
) -> None:
    filled = await _fill_covered_source(page, ats, pill=pill)
    assert filled.ok, filled.error
    assert (filled.expected, filled.actual) == (pill, [pill])


@pytest.mark.browser
async def test_workday_does_not_keep_a_source_pill_the_rule_would_not_pick(
    page: Page, ats: MockATS
) -> None:
    filled = await _fill_covered_source(page, ats, pill="Career Fair")
    _not_kept(filled)
    assert filled.actual == ["Career Fair"]


@pytest.mark.browser
async def test_workday_keeps_a_source_pill_only_for_a_saved_menu_path(
    page: Page, ats: MockATS
) -> None:
    _not_kept(await _fill_covered_source(page, ats, saved="Company careers page"))


@pytest.mark.browser
async def test_workday_does_not_keep_a_source_pill_over_his_own_answer(
    page: Page, ats: MockATS
) -> None:
    _not_kept(await _fill_covered_source(page, ats, by="human"))


@pytest.mark.browser
async def test_workday_takes_off_a_source_pill_it_cant_vouch_for_and_reads_the_menu(
    page: Page, ats: MockATS
) -> None:
    await page.goto(ats.capture_pages("workday-source-pill-unvouched")[0])
    adapter = WorkdayAdapter(pace=no_pause, page_timeout_ms=2_000)
    fields = await adapter.fields(page)
    source = next(f for f in fields if f.key.endswith("#source--source"))
    assert (source.options, source.current_value) == ([], ["LinkedIn"])
    assert covered_pick(source) == "LinkedIn"

    fresh = await adapter.uncover(page, source)

    assert fresh is not None
    assert fresh.key == source.key
    assert fresh.current_value is None
    assert fresh.options[:3] == ["Agency", "Acme Recruiter", "Employee Referral"]
    assert len(fresh.options) == 9
    job = JobContext(title="Engineer", company="Acme", description="", platforms=("workday",))
    answer = source_answer(fresh, job, None)
    assert isinstance(answer, Answer)
    report = await adapter.fill(page, [answer], Documents(), fields=[fresh])
    [filled] = report.fields
    assert filled.ok, filled.error
    assert filled.actual == ["LinkedIn"]


# Stops the search box's own handlers, so its menu never opens; the pill's x still works.
_DEAD_MENU_JS = """() => {
  const input = document.getElementById("source--source");
  for (const type of ["click", "keydown"]) {
    window.addEventListener(type, (event) => {
      if (event.target === input) event.stopImmediatePropagation();
    }, true);
  }
}"""


@pytest.mark.browser
async def test_workday_says_a_source_pill_is_off_when_the_menu_under_it_wont_open(
    page: Page, ats: MockATS
) -> None:
    await page.goto(ats.capture_pages("workday-source-pill-unvouched")[0])
    await page.evaluate(_DEAD_MENU_JS)
    adapter = WorkdayAdapter(pace=no_pause, page_timeout_ms=500)
    [source] = [f for f in await adapter.fields(page) if f.key.endswith("#source--source")]

    fresh = await adapter.uncover(page, source)

    # The pill is off the page either way, so the field can't still say it's there.
    assert fresh is not None
    assert (fresh.options, fresh.current_value) == ([], None)
    [now] = [f for f in await adapter.fields(page) if f.key == source.key]
    assert now.current_value is None


def _school_refused(filled: FieldFill) -> None:
    assert not filled.ok
    assert "no row is named" in (filled.error or "")


async def _pill_count(page: Page) -> int:
    return await page.locator(
        "[data-automation-id=formField-school] [data-automation-id=selectedItem]"
    ).count()


_TAKE_LONE_MATCH_JS = """name => {
  const input = document.querySelector("#education-30--school");
  const field = document.querySelector("[data-automation-id=formField-school]");
  input.addEventListener("keydown", (e) => {
    if (e.key !== "Enter" || !input.value) return;
    setTimeout(() => {
      field.querySelector("[data-automation-id=promptAriaInstruction]")
        .textContent = `1 item selected, ${name}`;
      const pill = document.createElement("div");
      pill.innerHTML = `
        <ul role="listbox" data-automation-id="selectedItemList" aria-label="items selected">
          <li role="presentation" data-automation-id="menuItem" data-automation-selected="true">
            <div role="option" data-automation-id="selectedItem"
                 aria-label="${name}, press delete to clear value.">
              <div data-automation-id="DELETE_charm" role="presentation" aria-hidden="true"
                   style="display:inline-block;width:20px;height:20px;background:#999"></div>
              <p data-automation-id="promptOption" data-automation-label="${name}">${name}</p>
            </div>
          </li>
        </ul>`;
      pill.querySelector("[data-automation-id=DELETE_charm]")
        .addEventListener("click", () => pill.remove());
      input.parentElement.after(pill);
      input.value = "";
    }, 300);
  });
}"""


async def _fill_school_the_search_takes_on_enter(
    page: Page,
    ats: MockATS,
    taken: str,
    school: str = "Northfield State University",
    exact_name: bool = False,
) -> FieldFill:
    await page.goto(ats.capture_pages("workday-school-lone-match")[0])
    adapter = WorkdayAdapter(pace=no_pause, page_timeout_ms=2_000)
    fields = await adapter.fields(page)
    field = next(f for f in fields if f.key.endswith("#education-30--school"))
    await page.evaluate(_TAKE_LONE_MATCH_JS, taken)
    report = await adapter.fill(
        page,
        [
            Answer(
                field_key=field.key,
                value=school,
                source="profile",
                confidence=0.95,
                exact_name=exact_name,
            )
        ],
        Documents(),
        fields=fields,
    )
    return next(f for f in report.fields if f.field_key == field.key)


@pytest.mark.browser
async def test_workday_school_the_search_takes_on_enter_counts_as_filled(
    page: Page, ats: MockATS
) -> None:
    filled = await _fill_school_the_search_takes_on_enter(page, ats, "Northfield State University")
    assert filled.ok, filled.error
    assert filled.actual == ["Northfield State University"]


@pytest.mark.browser
async def test_workday_counts_entries_after_the_step_draws_its_default_ones(
    page: Page, ats: MockATS
) -> None:
    await page.goto(ats.capture_pages("workday-experience-default-entries-late")[0])
    adapter = WorkdayAdapter(pace=no_pause, page_timeout_ms=5_000)
    short = await adapter.add_entries(page, {"Work Experience": 1, "Education": 1, "Languages": 1})
    await page.locator('[role=group][aria-labelledby="Languages-1-panel"]').wait_for(
        state="attached"
    )
    await page.get_by_text("Loading", exact=True).first.wait_for(state="detached")
    panels = await page.locator('[role=group][aria-labelledby$="-panel"]').evaluate_all(
        "els => els.map((e) => e.getAttribute('aria-labelledby'))"
    )
    assert short == []
    assert sorted(panels) == ["Education-1-panel", "Languages-1-panel", "Work-Experience-1-panel"]


@pytest.mark.browser
async def test_workday_page_error_after_next_is_reported(page: Page, ats: MockATS) -> None:
    await page.goto(ats.capture_pages("workday-page-error-after-next")[0])
    adapter = WorkdayAdapter(pace=no_pause, page_timeout_ms=4_000)
    with pytest.raises(StepError) as raised:
        await adapter.next_step(page)
    assert "Workday kept My Experience: Error - Page Error" in str(raised.value)
    assert "didn't move on" not in str(raised.value)
    assert await page.evaluate("window.nextClicks") == 2


@pytest.mark.browser
async def test_workday_page_error_after_next_is_tried_once_more(page: Page, ats: MockATS) -> None:
    await page.goto(ats.capture_pages("workday-page-error-after-next")[0] + "#fails=1")
    adapter = WorkdayAdapter(pace=no_pause, page_timeout_ms=4_000)
    assert await adapter.next_step(page)
    assert await page.evaluate("window.nextClicks") == 2


@pytest.mark.browser
async def test_workday_degree_takes_the_or_equivalent_level(
    page: Page, ats: MockATS, profile: Profile, master: MasterResume
) -> None:
    await page.goto(ats.capture_pages("workday-degree-or-equivalent")[0])
    adapter = WorkdayAdapter(pace=no_pause, page_timeout_ms=2_000)
    fields = await adapter.fields(page)
    field = next(f for f in fields if f.key.endswith("#education-29--degree"))
    assert "Bachelors Degree or Equivalent" in field.options
    found = entry_answer(field, profile, master)
    assert isinstance(found, Answer)
    assert found.value == "Bachelors Degree or Equivalent"
    report = await adapter.fill(page, [found], Documents(), fields=fields)
    filled = next(f for f in report.fields if f.field_key == field.key)
    assert filled.ok, filled.error
    assert filled.actual == "Bachelors Degree or Equivalent"


@pytest.mark.browser
async def test_workday_school_search_taking_a_different_school_is_not_accepted(
    page: Page, ats: MockATS
) -> None:
    filled = await _fill_school_the_search_takes_on_enter(page, ats, "Ohio State University")
    _not_kept(filled)


@pytest.mark.browser
async def test_workday_school_search_taking_a_different_school_is_taken_off(
    page: Page, ats: MockATS
) -> None:
    filled = await _fill_school_the_search_takes_on_enter(
        page, ats, "Ohio State University", exact_name=True
    )
    _school_refused(filled)
    assert await _pill_count(page) == 0


@pytest.mark.browser
async def test_workday_school_search_taking_a_near_name_is_not_accepted(
    page: Page, ats: MockATS
) -> None:
    filled = await _fill_school_the_search_takes_on_enter(
        page, ats, "The Northfield State University", exact_name=True
    )
    _school_refused(filled)
    assert await _pill_count(page) == 0


@pytest.mark.browser
async def test_workday_school_with_a_comma_the_search_takes_on_enter_counts_as_filled(
    page: Page, ats: MockATS
) -> None:
    school = "Northfield State University, Lakeside"
    filled = await _fill_school_the_search_takes_on_enter(
        page, ats, school, school=school, exact_name=True
    )
    assert filled.ok, filled.error
    assert filled.actual == [school]


# Workday's school search as one tenant's shows it: Enter opens a popup of the rows that contain the
# typed text, or one "No Items." row; the popup ignores Escape and closes on a click outside it.
# A pill's x removes it. With takeLone, a lone match becomes a pill on Enter and no popup opens.
# With cover, an empty popup (still loading) then opens over the pill list. With bare, the preloaded
# pills have no x and can't take focus.
_SCHOOL_POPUP_JS = """({schools, takeLone, preloaded, cover, bare}) => {
  const input = document.querySelector("#education-30--school");
  const field = document.querySelector("[data-automation-id=formField-school]");
  const close = () => document.querySelector("[data-automation-id=activeListContainer]")
    ?.closest("[data-behavior-click-outside-close]")?.remove();
  const count = () => {
    const n = field.querySelectorAll("[data-automation-id=selectedItem]").length;
    field.querySelector("[data-automation-id=promptAriaInstruction]")
      .textContent = `${n} item${n === 1 ? "" : "s"} selected`;
  };
  const row = (name) => `
    <div role="option" aria-label="${name}" data-automation-id="menuItem">
      <div data-automation-id="promptOption" data-automation-label="${name}">${name}</div>
    </div>`;
  window.__deletes = 0;
  document.addEventListener("keydown", (e) => {
    // Playwright's fill("") presses Delete in the box itself; only a press elsewhere hit a pill.
    if (e.key === "Delete" && e.target !== input) window.__deletes += 1;
  });
  const take = (name, plain = false) => {
    const pill = document.createElement("div");
    pill.innerHTML = `
      <ul role="listbox" data-automation-id="selectedItemList" aria-label="items selected">
        <li role="presentation" data-automation-id="menuItem" data-automation-selected="true">
          <div role="option" data-automation-id="selectedItem" ${plain ? "" : 'tabindex="-1"'}
               aria-label="${name}, press delete to clear value.">
            ${plain ? "" : `<div data-automation-id="DELETE_charm" role="presentation"
                 aria-hidden="true"
                 style="display:inline-block;width:20px;height:20px;background:#999"></div>`}
            <p data-automation-id="promptOption" data-automation-label="${name}">${name}</p>
          </div>
        </li>
      </ul>`;
    pill.querySelector("[data-automation-id=DELETE_charm]")?.addEventListener("click", () => {
      pill.remove();
      count();
    });
    input.parentElement.after(pill);
    input.value = "";
    close();
    count();
  };
  const covering = () => {
    const list = field.querySelector("[data-automation-id=selectedItemList]");
    if (!cover || !list) return;
    const r = list.getBoundingClientRect();
    const popup = document.createElement("div");
    popup.setAttribute("data-behavior-click-outside-close", "topmost");
    popup.setAttribute("data-popper-placement", "bottom");
    popup.style.cssText = `position:absolute;z-index:10;background:#fff;left:${r.left + scrollX}px;
      top:${r.top + scrollY}px;width:${r.width}px;height:${r.height}px`;
    popup.innerHTML = `<div role="listbox" data-automation-id="activeListContainer"
      aria-label="Options Expanded"></div>`;
    document.body.append(popup);
  };
  for (const name of [preloaded].flat()) if (name) take(name, bare);
  input.addEventListener("keydown", (e) => {
    if (e.key !== "Enter" || !input.value) return;
    close();
    const typed = input.value.toLowerCase();
    const found = schools.filter((s) => s.toLowerCase().includes(typed));
    if (takeLone && found.length === 1) {
      setTimeout(() => {
        take(found[0]);
        covering();
      }, 100);
      return;
    }
    const popup = document.createElement("div");
    popup.setAttribute("data-behavior-click-outside-close", "topmost");
    popup.setAttribute("data-popper-placement", "bottom");
    popup.innerHTML = `<div role="listbox" data-automation-id="activeListContainer"
      aria-label="Options Expanded">${(found.length ? found : ["No Items."]).map(row).join("")}
      </div>`;
    if (found.length) {
      for (const el of popup.querySelectorAll("[role=option]")) {
        el.addEventListener("click", () => take(el.getAttribute("aria-label")));
      }
    }
    input.parentElement.after(popup);
  });
  document.addEventListener("click", (e) => {
    if (!e.target.closest("[data-behavior-click-outside-close]")) close();
  });
}"""


async def _fill_school_from_popup(
    page: Page,
    ats: MockATS,
    schools: list[str],
    answer: Answer,
    *,
    take_lone: bool = False,
    preloaded: str | list[str] | None = None,
    cover: bool = False,
    bare: bool = False,
    fail_search: pytest.MonkeyPatch | None = None,
) -> tuple[FieldFill, str, int]:
    await page.goto(ats.capture_pages("workday-school-lone-match")[0])
    adapter = WorkdayAdapter(pace=no_pause, page_timeout_ms=2_000)
    await page.evaluate(
        _SCHOOL_POPUP_JS,
        {
            "schools": schools,
            "takeLone": take_lone,
            "preloaded": preloaded,
            "cover": cover,
            "bare": bare,
        },
    )
    if fail_search is not None:
        search = adapter._suggestions
        calls = 0

        # The second search is the one whose lone match Enter takes as a wrong pill.
        async def broken(*args: object, **kwargs: object) -> object:
            nonlocal calls
            calls += 1
            if calls == 1:
                return await search(*args, **kwargs)  # type: ignore[arg-type]
            with contextlib.suppress(FillError):
                await search(*args, **kwargs)  # type: ignore[arg-type]
            raise PlaywrightError("boom")

        fail_search.setattr(adapter, "_suggestions", broken)
    fields = await adapter.fields(page)
    field = next(f for f in fields if f.key.endswith("#education-30--school"))
    report = await adapter.fill(
        page,
        [answer.model_copy(update={"field_key": field.key})],
        Documents(),
        fields=fields,
    )
    filled = next(f for f in report.fields if f.field_key == field.key)
    return (
        filled,
        await page.locator("#education-30--school").input_value(),
        await page.locator("[data-automation-id=activeListContainer]").count(),
    )


def _school_answer(value: str, aliases: list[str] | None = None) -> Answer:
    return Answer(
        field_key="",
        value=value,
        source="profile",
        confidence=0.95,
        exact_name=True,
        aliases=aliases or [],
    )


_FULL_NAME = "Northfield College and State University"


@pytest.mark.browser
async def test_workday_school_no_items_searches_the_start_and_takes_the_exact_row(
    page: Page, ats: MockATS
) -> None:
    filled, shown, menus = await _fill_school_from_popup(
        page,
        ats,
        ["Northfield College & State University", "Northfield College of Art"],
        _school_answer(_FULL_NAME),
    )
    assert filled.ok, filled.error
    assert filled.actual == ["Northfield College & State University"]
    assert (shown, menus, await _pill_count(page)) == ("", 0, 1)


@pytest.mark.browser
async def test_workday_school_no_items_tries_an_other_name(page: Page, ats: MockATS) -> None:
    filled, shown, menus = await _fill_school_from_popup(
        page, ats, ["Northfield State"], _school_answer(_FULL_NAME, ["Northfield State"])
    )
    assert filled.ok, filled.error
    assert filled.actual == ["Northfield State"]
    assert (shown, menus, await _pill_count(page)) == ("", 0, 1)


@pytest.mark.browser
async def test_workday_school_lone_match_of_another_school_is_removed(
    page: Page, ats: MockATS
) -> None:
    filled, shown, _ = await _fill_school_from_popup(
        page, ats, ["Northfield College of Art"], _school_answer(_FULL_NAME), take_lone=True
    )
    _school_refused(filled)
    assert (shown, await _pill_count(page)) == ("", 0)


@pytest.mark.browser
async def test_workday_school_wrong_pill_is_removed_before_searching(
    page: Page, ats: MockATS
) -> None:
    filled, shown, menus = await _fill_school_from_popup(
        page, ats, [_FULL_NAME], _school_answer(_FULL_NAME), preloaded="Ohio State University"
    )
    assert filled.ok, filled.error
    assert filled.actual == [_FULL_NAME]
    assert (shown, menus, await _pill_count(page)) == ("", 0, 1)


@pytest.mark.browser
async def test_workday_school_no_exact_row_leaves_the_field_empty(page: Page, ats: MockATS) -> None:
    filled, shown, menus = await _fill_school_from_popup(
        page,
        ats,
        ["Northfield College of Art", "Northfield College for the Deaf"],
        _school_answer(_FULL_NAME),
        preloaded="Ohio State University",
    )
    _school_refused(filled)
    assert (shown, menus, await _pill_count(page)) == ("", 0, 0)


@pytest.mark.browser
async def test_workday_school_with_the_exact_pill_already_there_keeps_it(
    page: Page, ats: MockATS
) -> None:
    filled, _, _ = await _fill_school_from_popup(
        page, ats, [_FULL_NAME], _school_answer(_FULL_NAME), preloaded=_FULL_NAME
    )
    assert filled.ok, filled.error
    assert (filled.actual, await _pill_count(page)) == ([_FULL_NAME], 1)


@pytest.mark.browser
async def test_workday_school_two_pills_one_exact_keeps_it_without_searching(
    page: Page, ats: MockATS
) -> None:
    filled, _, _ = await _fill_school_from_popup(
        page,
        ats,
        [_FULL_NAME],
        _school_answer(_FULL_NAME),
        take_lone=True,
        preloaded=["Ohio State University", _FULL_NAME],
    )
    assert filled.ok, filled.error
    assert (filled.actual, await _pill_count(page)) == ([_FULL_NAME], 1)


@pytest.mark.browser
async def test_workday_school_popup_over_a_wrong_pill_is_closed_before_it_is_taken_off(
    page: Page, ats: MockATS
) -> None:
    filled, shown, menus = await _fill_school_from_popup(
        page,
        ats,
        ["Northfield College of Art"],
        _school_answer(_FULL_NAME),
        take_lone=True,
        cover=True,
    )
    _school_refused(filled)
    assert (shown, menus, await _pill_count(page)) == ("", 0, 0)


@pytest.mark.browser
async def test_workday_school_pill_that_cannot_take_focus_gets_no_delete_key(
    page: Page, ats: MockATS
) -> None:
    filled, _, _ = await _fill_school_from_popup(
        page,
        ats,
        [_FULL_NAME],
        _school_answer(_FULL_NAME),
        preloaded="Ohio State University",
        bare=True,
    )
    assert not filled.ok
    assert "could not be taken off" in (filled.error or "")
    assert await page.evaluate("window.__deletes") == 0
    assert await _pill_count(page) == 1
    assert filled.actual == ["Ohio State University"]


@pytest.mark.browser
async def test_workday_school_reads_the_whole_form_only_before_and_after_filling(
    page: Page, ats: MockATS, monkeypatch: pytest.MonkeyPatch
) -> None:
    reads = 0
    read_form = WorkdayAdapter._current

    async def counting(self: WorkdayAdapter, page: Page) -> object:
        nonlocal reads
        reads += 1
        return await read_form(self, page)

    monkeypatch.setattr(WorkdayAdapter, "_current", counting)
    filled, _, _ = await _fill_school_from_popup(
        page,
        ats,
        ["Northfield College & State University", "Northfield College of Art"],
        _school_answer(_FULL_NAME),
        preloaded="Ohio State University",
    )
    assert filled.ok
    assert filled.actual == ["Northfield College & State University"]
    assert await _pill_count(page) == 1
    assert reads == 2


@pytest.mark.browser
async def test_workday_school_cleanup_takes_the_pill_off_when_closing_menus_fails(
    page: Page, ats: MockATS, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def broken(*args: object, **kwargs: object) -> None:
        raise PlaywrightError("boom")

    monkeypatch.setattr("teky.apply.adapters.workday.close_menus", broken)
    filled, _, _ = await _fill_school_from_popup(
        page,
        ats,
        ["Northfield College of Art"],
        _school_answer(_FULL_NAME),
        take_lone=True,
    )
    assert not filled.ok
    assert await _pill_count(page) == 0


@pytest.mark.browser
async def test_workday_school_error_mid_search_takes_the_wrong_pill_off(
    page: Page, ats: MockATS, monkeypatch: pytest.MonkeyPatch
) -> None:
    filled, shown, menus = await _fill_school_from_popup(
        page,
        ats,
        ["Northfield College of Art"],
        _school_answer(_FULL_NAME),
        take_lone=True,
        fail_search=monkeypatch,
    )
    assert not filled.ok
    assert (shown, menus, await _pill_count(page)) == ("", 0, 0)


_SCHOOL_SEARCH_JS = """rows => {
  const input = document.querySelector("#school");
  input.addEventListener("input", () => {
    document.querySelector("[role=listbox]")?.remove();
    if (!input.value) return;
    const list = document.createElement("div");
    list.setAttribute("role", "listbox");
    list.innerHTML = rows.map(r => `<div role=option>${r}</div>`).join("");
    for (const row of list.children) row.addEventListener("click", () => {
      input.value = row.textContent;
      list.remove();
    });
    document.body.appendChild(list);
  });
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") document.querySelector("[role=listbox]")?.remove();
  });
}"""


async def _fill_school_search_box(
    page: Page, rows: list[str], school: Answer
) -> tuple[FieldFill, str, int]:
    await page.set_content("<label for=school>School</label><input id=school role=combobox>")
    await page.evaluate(_SCHOOL_SEARCH_JS, rows)
    field = FormField(key="#school", label="School", kind="combobox", options=[])
    adapter = GenericAdapter(pace=no_pause, settle_ms=300)
    report = await adapter.fill(page, [school], Documents(), fields=[field])
    (filled,) = report.fields
    return (
        filled,
        await page.locator("#school").input_value(),
        await page.locator("[role=listbox]").count(),
    )


@pytest.mark.browser
async def test_a_search_box_takes_a_school_only_by_its_exact_name(page: Page) -> None:
    rows = ["The Northfield State University", "Northfield Community College"]
    school = Answer(
        field_key="#school",
        value="Northfield State University",
        source="profile",
        confidence=0.95,
        exact_name=True,
    )
    filled, shown, menus = await _fill_school_search_box(page, rows, school)
    assert not filled.ok
    assert shown not in rows
    assert menus == 0

    named = school.model_copy(update={"aliases": ["Northfield State"]})
    filled, shown, menus = await _fill_school_search_box(
        page, ["Northfield State", "Northfield Community College"], named
    )
    assert filled.ok, filled.error
    assert filled.actual == "Northfield State"
    assert shown == "Northfield State"
    assert menus == 0


@pytest.mark.browser
async def test_a_search_box_saying_no_results_leaves_a_school_unfilled(page: Page) -> None:
    school = Answer(
        field_key="#school",
        value="Northfield State University",
        source="profile",
        confidence=0.95,
        exact_name=True,
    )
    filled, shown, menus = await _fill_school_search_box(page, ["No results"], school)
    assert not filled.ok
    assert (shown, menus) == ("", 0)

    named = school.model_copy(update={"aliases": ["Northfield State"]})
    filled, shown, menus = await _fill_school_search_box(page, ["No results"], named)
    assert not filled.ok
    assert (shown, menus) == ("", 0)


@pytest.mark.browser
@pytest.mark.parametrize(
    ("status", "blockers"),
    [
        (404, [POSTING_CLOSED]),
        (410, [POSTING_CLOSED]),
        (200, []),
        (503, [SERVER_ERROR.format(status=503)]),
    ],
)
async def test_a_company_job_page_that_answers_gone_is_a_closed_posting(
    page: Page, status: int, blockers: list[str]
) -> None:
    body = (CAPTURES / "company-page-404" / "page-1.html").read_text()

    async def job_page(route: Route) -> None:
        await route.fulfill(status=status, content_type="text/html", body=body)

    url = "https://www.example-careers.test/job/123?gh_jid=123"
    await page.route(url, job_page)
    await page.goto(url)
    assert await GenericAdapter().detect_blockers(page) == blockers


@pytest.mark.browser
async def test_a_closed_posting_under_the_sites_job_search_is_still_closed(page: Page) -> None:
    await page.set_content(
        '<form role=search><input name=q aria-label="Search jobs"><button>Search</button></form>'
        "<p>This job is no longer available.</p>"
    )
    assert await GenericAdapter().detect_blockers(page) == [POSTING_CLOSED]


@pytest.mark.browser
@pytest.mark.parametrize(
    ("capture", "status", "blockers"),
    [
        ("lever-posting-404", 404, [POSTING_CLOSED]),
        ("lever-posting-404", 410, [POSTING_CLOSED]),
        ("lever-posting-500", 500, [SERVER_ERROR.format(status=500)]),
    ],
)
@pytest.mark.parametrize(
    ("adapter", "url"),
    [
        (LeverAdapter(), "https://jobs.lever.co/acme/8f1e2d3c"),
        (GreenhouseAdapter(), "https://job-boards.greenhouse.io/acme/jobs/123"),
    ],
)
async def test_a_form_page_that_answers_an_error_is_a_blocker_not_a_crash(
    page: Page,
    *,
    capture: str,
    status: int,
    blockers: list[str],
    adapter: LeverAdapter | GreenhouseAdapter,
    url: str,
) -> None:
    body = (CAPTURES / capture / "page-1.html").read_text()

    async def error_page(route: Route) -> None:
        await route.fulfill(status=status, content_type="text/html", body=body)

    async def offline(route: Route) -> None:
        await route.abort()

    # The page sits at the real site's address, so its fonts and anything else it asks for would
    # otherwise go out to that site.
    await page.route("**/*", offline)
    await page.route(f"{adapter.application_url(url)}**", error_page)
    await adapter.open(page, url)
    assert await adapter.detect_blockers(page) == blockers


# A routed redirect's next hop is not intercepted, so a real chain through greenhouse.io can't be
# served offline; these open the error URL itself and let it redirect on to a local page.
@pytest.mark.browser
@pytest.mark.parametrize("on_to_careers_page", [False, True])
async def test_greenhouse_posting_redirected_to_the_board_with_error_is_closed(
    page: Page, ats: MockATS, *, on_to_careers_page: bool
) -> None:
    folder = CAPTURES / "greenhouse-posting-closed-redirect"
    careers = ats.url("capture/greenhouse-posting-closed-redirect/page-2")

    async def board(route: Route) -> None:
        if on_to_careers_page:
            await route.fulfill(status=302, headers={"location": careers})
        else:
            body = (folder / "page-1.html").read_text()
            await route.fulfill(status=200, content_type="text/html", body=body)

    await page.route(re.compile(r"^https://job-boards\.greenhouse\.io/acme\?error=true$"), board)
    adapter = GreenhouseAdapter(pace=no_pause)
    await asyncio.wait_for(
        adapter.open(page, "https://job-boards.greenhouse.io/acme?error=true"), 5
    )
    assert await adapter.detect_blockers(page) == [POSTING_CLOSED]


@pytest.mark.parametrize(
    ("urls", "closed"),
    [
        (["https://job-boards.greenhouse.io/acme?error=true"], True),
        (
            [
                "https://www.example-careers.test/job-listings",
                "https://job-boards.greenhouse.io/acme?error=true",
                "https://job-boards.greenhouse.io/acme/jobs/123",
            ],
            True,
        ),
        (["https://boards.greenhouse.io/acme?error=job_board_inactive"], True),
        (["https://job-boards.greenhouse.io/acme/jobs/123"], False),
        # Greenhouse sends a form that failed validation back to its own job page like this.
        (["https://job-boards.greenhouse.io/acme/jobs/123?error=true"], False),
        (["https://www.example-careers.test/job-listings?error=true"], False),
    ],
)
def test_greenhouse_error_redirect_is_read_from_the_urls_a_page_came_through(
    urls: list[str], *, closed: bool
) -> None:
    assert redirected_to_closed_board(urls) is closed


@pytest.mark.browser
async def test_greenhouse_error_query_on_a_page_with_the_form_is_not_closed(page: Page) -> None:
    body = (CAPTURES / "greenhouse-form-remounts" / "page-1.html").read_text()

    async def job_page(route: Route) -> None:
        await route.fulfill(status=200, content_type="text/html", body=body)

    await page.route("https://job-boards.greenhouse.io/acme/jobs/123**", job_page)
    adapter = GreenhouseAdapter(pace=no_pause)
    await asyncio.wait_for(
        adapter.open(page, "https://job-boards.greenhouse.io/acme/jobs/123?error=true"), 5
    )
    assert await page.locator("#application-form").count() == 1
    assert POSTING_CLOSED not in await adapter.detect_blockers(page)


@pytest.mark.browser
@pytest.mark.parametrize(
    ("message", "blockers"),
    [
        ("The page you are looking for doesn't exist.", [POSTING_CLOSED]),
        ("Something went wrong. Please refresh the page and then try again.", None),
    ],
)
async def test_a_workday_page_that_says_it_does_not_exist_is_a_closed_posting_at_once(
    page: Page, message: str, blockers: list[str] | None
) -> None:
    body = (CAPTURES / "workday-job-not-found" / "page-1.html").read_text()
    body = body.replace("The page you are looking for doesn't exist.", message)

    async def shell(route: Route) -> None:
        await route.fulfill(status=200, content_type="text/html", body=body)

    await page.route("https://acme.wd5.myworkdayjobs.com/**", shell)
    adapter = WorkdayAdapter(page_timeout_ms=5_000)
    started = time.monotonic()
    await adapter.open(page, "https://acme.wd5.myworkdayjobs.com/External/job/Remote/Engineer_R123")
    took = time.monotonic() - started
    found = await adapter.detect_blockers(page)
    if blockers is None:
        assert POSTING_CLOSED not in found
    else:
        assert found == blockers
        assert took < 2


@pytest.mark.browser
async def test_a_workday_outage_page_is_site_down_not_a_missing_form(page: Page) -> None:
    body = (CAPTURES / "workday-outage-maintenance" / "page-1.html").read_text()

    async def shell(route: Route) -> None:
        await route.fulfill(status=200, content_type="text/html", body=body)

    await page.route("https://acme.wd1.myworkdayjobs.com/**", shell)
    # The default page timeout: the outage page ends the wait for Apply rather than timing out.
    adapter = WorkdayAdapter()
    started = time.monotonic()
    await adapter.open(page, "https://acme.wd1.myworkdayjobs.com/External/job/Remote/Engineer_R123")
    assert time.monotonic() - started < 10
    assert await adapter.detect_blockers(page) == [SITE_DOWN]


@pytest.mark.browser
@pytest.mark.parametrize(
    ("text", "blockers"),
    [
        ("We are experiencing a service interruption.", [SITE_DOWN]),
        ("The site is down for scheduled maintenance.", [SITE_DOWN]),
        ("This position is currently unavailable.", []),
        # Only a heading or the title saying so means the site; a job description's line doesn't.
        ("Visa sponsorship is currently unavailable.", []),
        ("Live chat is currently unavailable.", []),
    ],
)
async def test_a_page_without_a_form_that_says_it_is_down_is_site_down_unless_it_is_about_the_job(
    page: Page, text: str, blockers: list[str]
) -> None:
    await page.set_content(f"<h1>Software Engineer</h1><p>{text}</p>")
    assert await GenericAdapter().detect_blockers(page) == blockers


@pytest.mark.browser
async def test_a_page_headed_currently_unavailable_is_site_down(page: Page) -> None:
    await page.set_content("<h2>Careers is currently unavailable.</h2><p>Please come back.</p>")
    assert await GenericAdapter().detect_blockers(page) == [SITE_DOWN]


@pytest.mark.browser
async def test_a_maintenance_banner_over_a_form_is_not_site_down(page: Page) -> None:
    await page.set_content(
        "<p>The site will be down for scheduled maintenance on Saturday.</p>"
        "<form><label>Email <input name='email' type='email'></label></form>"
    )
    assert await GenericAdapter().detect_blockers(page) == []


@pytest.mark.browser
@pytest.mark.parametrize(
    "body",
    [
        "<h1>Acme Careers</h1><p>We are currently undergoing scheduled maintenance.</p>",
        "<h2>Careers is temporarily unavailable</h2>",
    ],
    ids=["says-maintenance", "heading"],
)
@pytest.mark.parametrize(
    ("adapter", "url"),
    [
        (GreenhouseAdapter(pace=no_pause), "https://job-boards.greenhouse.io/acme/jobs/123"),
        (LeverAdapter(pace=no_pause), "https://jobs.lever.co/acme/123"),
        (AshbyAdapter(pace=no_pause), "https://jobs.ashbyhq.com/acme/0badf00d"),
    ],
    ids=["greenhouse", "lever", "ashby"],
)
async def test_a_board_maintenance_page_is_site_down_not_a_form_timeout(
    page: Page, adapter: GenericAdapter, url: str, body: str
) -> None:
    async def shell(route: Route) -> None:
        await route.fulfill(status=200, content_type="text/html", body=body)

    await page.route(f"https://{urlsplit(url).netloc}/**", shell)
    await asyncio.wait_for(adapter.open(page, url), 5)
    assert await adapter.detect_blockers(page) == [SITE_DOWN]


@pytest.mark.browser
async def test_an_ashby_banner_before_the_form_draws_is_not_site_down(page: Page) -> None:
    body = (
        "<p>The site will be down for scheduled maintenance on Saturday.</p>"
        "<script>setTimeout(() => {"
        "const d = document.createElement('div');"
        "d.className = 'ashby-application-form-container';"
        "d.innerHTML = '<label>Email <input type=email name=email></label>';"
        "document.body.appendChild(d);"
        "}, 500);</script>"
    )

    async def shell(route: Route) -> None:
        await route.fulfill(status=200, content_type="text/html", body=body)

    await page.route("https://jobs.ashbyhq.com/**", shell)
    adapter = AshbyAdapter(pace=no_pause)
    await asyncio.wait_for(adapter.open(page, "https://jobs.ashbyhq.com/acme/0badf00d"), 5)
    assert await adapter.detect_blockers(page) == []


@pytest.mark.browser
async def test_a_hidden_maintenance_text_is_not_a_down_sign(page: Page) -> None:
    await page.set_content("<div hidden>We are currently undergoing scheduled maintenance.</div>")
    assert await GenericAdapter()._down_signs(page).count() == 0


@pytest.mark.browser
@pytest.mark.parametrize(
    ("adapter", "url"),
    [
        (GreenhouseAdapter(pace=no_pause), "https://job-boards.greenhouse.io/acme/jobs/123"),
        (LeverAdapter(pace=no_pause), "https://jobs.lever.co/acme/123"),
        (AshbyAdapter(pace=no_pause), "https://jobs.ashbyhq.com/acme/0badf00d"),
    ],
    ids=["greenhouse", "lever", "ashby"],
)
async def test_a_board_unavailable_title_is_site_down_not_a_form_timeout(
    page: Page, adapter: GenericAdapter, url: str
) -> None:
    body = (
        "<html><head><title>Careers is temporarily unavailable</title></head><body></body></html>"
    )

    async def shell(route: Route) -> None:
        await route.fulfill(status=200, content_type="text/html", body=body)

    await page.route(f"https://{urlsplit(url).netloc}/**", shell)
    await asyncio.wait_for(adapter.open(page, url), 5)
    assert await adapter.detect_blockers(page) == [SITE_DOWN]


_VERIFY_ERROR = """<div data-automation-id="errorMessage" role="alert">
            Verify your account before you sign in or request a verification email.
          </div>"""
_VERIFY_ALERT = """<div data-automation-id="alertMessage" role="alert">
      An email has been sent to you. Please verify your account.
    </div>"""


@pytest.mark.browser
@pytest.mark.parametrize("alert", [None, "inside", "outside"])
async def test_a_workday_sign_in_asking_for_verification_reads_as_verify(
    page: Page, alert: str | None
) -> None:
    body = (CAPTURES / "workday-sign-in-verify-pending" / "page-1.html").read_text()
    assert _VERIFY_ERROR in body
    # Another tenant says it in an alertMessage instead, in or beside the sign-in box.
    if alert == "inside":
        body = body.replace(_VERIFY_ERROR, _VERIFY_ALERT)
    elif alert == "outside":
        body = body.replace(_VERIFY_ERROR, "").replace(
            '<div data-automation-id="signInContent">',
            f'{_VERIFY_ALERT}\n    <div data-automation-id="signInContent">',
        )

    async def shell(route: Route) -> None:
        await route.fulfill(status=200, content_type="text/html", body=body)

    await page.route("https://acme.wd5.myworkdayjobs.com/**", shell)
    await page.goto("https://acme.wd5.myworkdayjobs.com/External/job/Remote/Engineer_R123")
    adapter = WorkdayAdapter(page_timeout_ms=5_000)

    assert await adapter._auth_answer(page) == "verify"


@pytest.mark.browser
async def test_the_resend_button_matches_the_real_capture(page: Page) -> None:
    body = (CAPTURES / "workday-sign-in-verify-pending" / "page-1.html").read_text()

    async def shell(route: Route) -> None:
        await route.fulfill(status=200, content_type="text/html", body=body)

    await page.route("https://acme.wd5.myworkdayjobs.com/**", shell)
    await page.goto("https://acme.wd5.myworkdayjobs.com/External/job/Remote/Engineer_R123")

    button = page.locator(_RESEND)
    assert await button.count() == 1
    assert (await button.inner_text()).strip() == "Resend Account Verification"


@pytest.mark.browser
async def test_a_workday_sign_in_saying_an_email_was_sent_reads_as_verify(page: Page) -> None:
    body = (CAPTURES / "workday-sign-in-email-sent" / "page-1.html").read_text()

    async def shell(route: Route) -> None:
        await route.fulfill(status=200, content_type="text/html", body=body)

    await page.route("https://acme.wd5.myworkdayjobs.com/**", shell)
    await page.goto("https://acme.wd5.myworkdayjobs.com/External/job/Remote/Engineer_R123")
    adapter = WorkdayAdapter(page_timeout_ms=5_000)
    assert await adapter._auth_answer(page) == "verify"


@pytest.mark.browser
@pytest.mark.parametrize("status", [404, 500])
async def test_a_form_on_a_page_that_answers_an_error_is_not_blocked(
    page: Page, status: int
) -> None:
    async def job_page(route: Route) -> None:
        body = '<form><label for="n">Full name</label><input id="n" type="text"></form>'
        await route.fulfill(status=status, content_type="text/html", body=body)

    url = "https://www.example-careers.test/job/123?gh_jid=123"
    await page.route(url, job_page)
    await page.goto(url)
    assert await GenericAdapter().detect_blockers(page) == []


@pytest.mark.browser
async def test_workday_markup_on_a_workday_host_needs_an_account(page: Page) -> None:
    async def tenant(route: Route) -> None:
        await route.fulfill(content_type="text/html", body=(PAGES / "login_wall.html").read_text())

    url = "https://acme.wd5.myworkdayjobs.com/en-US/Careers/job/Engineer_R123"
    await page.route(url, tenant)
    await page.goto(url)
    assert await WorkdayAdapter().detect_blockers(page) == [WORKDAY_ACCOUNT]


@pytest.mark.browser
async def test_test_hook_attributes_alone_are_not_workday(page: Page) -> None:
    await page.set_content(
        '<form><label>Name <input name=name data-automation-id="name"></label>'
        '<label>Resume <input type=file name=resume data-automation-id="resume"></label>'
        '<button data-automation-id="submit">Submit</button></form>'
    )
    assert await GenericAdapter().detect_blockers(page) == []


@pytest.mark.browser
async def test_a_plain_login_page_is_a_blocker(page: Page) -> None:
    await page.set_content(
        "<h1>Acme Careers</h1><form><input name=email><input type=password name=pw>"
        "<button>Sign in</button></form>"
    )
    assert await GenericAdapter().detect_blockers(page) == [
        "the form wants a login or a new account"
    ]


@pytest.mark.browser
async def test_a_header_sign_in_link_over_a_long_form_is_no_login_wall(page: Page) -> None:
    # Eightfold: "Sign In" in the header, the resume a drop zone with its file input hidden.
    await page.set_content(
        '<nav><a href="/login">Sign In</a></nav><form><input type=file hidden name=resume>'
        "<input name=first><input name=last><input type=email name=email>"
        "<input type=tel name=phone></form>"
    )
    assert await GenericAdapter().detect_blockers(page) == []


@pytest.mark.browser
async def test_a_footer_sign_in_on_a_careers_search_capture_is_no_login_wall(
    page: Page, ats: MockATS
) -> None:
    # Stripe: the role search page, with a "Sign in" link and a newsletter box in its site footer.
    await page.goto(ats.capture_pages("stripe-careers-search-footer-sign-in")[0])
    assert not (await read_signals(page)).login_wall
    assert await GenericAdapter().detect_blockers(page) == []
    assert await GenericAdapter(pace=no_pause).fields(page) == []


@pytest.mark.browser
async def test_filter_menus_on_a_careers_search_capture_are_no_questions(
    page: Page, ats: MockATS
) -> None:
    # Stripe: the role search page's filter chips and footer country picker are listbox buttons.
    await page.goto(ats.capture_pages("stripe-careers-search-filter-menus")[0])
    assert await GenericAdapter(pace=no_pause).fields(page) == []
    assert await GenericAdapter().detect_blockers(page) == []


@pytest.mark.browser
async def test_a_job_link_landing_on_the_careers_search_list_is_closed(
    page: Page, ats: MockATS
) -> None:
    # Stripe: a taken-down posting's link ends on the role search, which links to other postings.
    url = ats.url("capture/stripe-careers-search-posting-closed/page-1?gh_jid=8043052")
    adapter = adapter_for(url, pace=no_pause)
    await adapter.open(page, url)
    assert await adapter.detect_blockers(page) == [POSTING_CLOSED]


@pytest.mark.browser
async def test_a_careers_list_that_links_the_asked_posting_is_not_closed(
    page: Page, ats: MockATS
) -> None:
    url = ats.url("capture/stripe-careers-search-posting-closed/page-1?gh_jid=8144196")
    adapter = adapter_for(url, pace=no_pause)
    await adapter.open(page, url)
    assert await adapter.detect_blockers(page) == []


_SIMILAR_JOBS = (
    "<aside><h2>Similar jobs</h2>"
    '<a href="/careers/jobs/123457">Data Analyst</a>'
    '<a href="/careers/jobs/123458">Data Scientist</a>'
    '<a href="/careers/jobs/123459">ML Engineer</a></aside>'
)


@pytest.mark.browser
async def test_a_live_posting_with_a_similar_jobs_list_is_not_closed(page: Page) -> None:
    url = "https://careers.example.test/careers/jobs/123456/data-engineer"
    body = (
        "<main><h1>Data Engineer</h1><p>Build our pipelines.</p>"
        "<button aria-haspopup=menu>Apply</button></main>" + _SIMILAR_JOBS
    )

    async def job_page(route: Route) -> None:
        await route.fulfill(content_type="text/html", body=body)

    await page.route(url, job_page)
    adapter = adapter_for(url, pace=no_pause)
    await adapter.open(page, url)
    assert await adapter.detect_blockers(page) == []


@pytest.mark.browser
async def test_ids_in_links_to_other_sites_are_no_job_list(page: Page) -> None:
    url = "https://careers.example.test/careers/search?gh_jid=123456"
    body = (
        "<main><h1>Careers</h1><button aria-haspopup=menu>Apply</button>"
        '<a href="https://reviews.example.test/Reviews/Example-E1635431.htm">Reviews</a>'
        '<a href="https://social.example.test/example/status/1035385821">News</a>'
        '<a href="https://press.example.test/2026/story-4402211">Press</a></main>'
    )

    async def job_page(route: Route) -> None:
        await route.fulfill(content_type="text/html", body=body)

    await page.route(url, job_page)
    adapter = adapter_for(url, pace=no_pause)
    await adapter.open(page, url)
    assert await adapter.detect_blockers(page) == []


@pytest.mark.browser
async def test_a_posting_reached_through_apply_on_another_site_is_not_closed(
    page: Page,
) -> None:
    url = "https://careers.example.test/careers/jobs/123456"
    ats_url = "https://jobs.ats.test/example/job/98765"
    careers = f'<main><h1>Data Engineer</h1><a href="{ats_url}">Apply</a></main>'
    posting = (
        "<main><h1>Data Engineer</h1><button>Continue</button></main>"
        "<aside><h2>Other jobs at Example</h2>"
        '<a href="/example/job/98766">Data Analyst</a>'
        '<a href="/example/job/98767">Data Scientist</a>'
        '<a href="/example/job/98768">ML Engineer</a></aside>'
    )

    def serve_body(body: str) -> Callable[[Route], Awaitable[None]]:
        async def handler(route: Route) -> None:
            await route.fulfill(content_type="text/html", body=body)

        return handler

    await page.route(url, serve_body(careers))
    await page.route(ats_url, serve_body(posting))
    adapter = adapter_for(url, pace=no_pause)
    await adapter.open(page, url)
    assert page.url == ats_url
    assert await adapter.detect_blockers(page) == []


@pytest.mark.browser
async def test_a_listbox_button_in_the_site_footer_is_no_question(page: Page) -> None:
    await page.set_content(
        "<main><input name=first></main>"
        "<footer><button type=button aria-haspopup=listbox>Country</button></footer>"
    )
    fields = await GenericAdapter(pace=no_pause).fields(page)
    assert [f.kind for f in fields] == ["text"]


@pytest.mark.browser
async def test_listbox_menus_beside_a_form_search_box_are_still_read(page: Page) -> None:
    await page.set_content(
        "<form><input type=search aria-label=Search><button type=button aria-haspopup=listbox>"
        "Country</button><input type=tel name=phone></form>"
    )
    fields = await GenericAdapter(pace=no_pause).fields(page)
    assert any(f.kind == "combobox" for f in fields)


@pytest.mark.browser
async def test_a_sign_in_in_the_page_header_is_still_a_login_wall(page: Page) -> None:
    await page.set_content(
        "<header><a href=/login>Sign in</a></header><main><input type=email name=e></main>"
    )
    assert await GenericAdapter().detect_blockers(page) == [
        "the form wants a login or a new account"
    ]


@pytest.mark.browser
@pytest.mark.parametrize(
    "html",
    [
        "<div role=dialog><input type=email name=e><footer><button>Sign in</button></footer></div>",
        "<form><input type=email name=e><footer><a href=/login>Log in</a></footer></form>",
        "<main><a href=/login>Log in</a><input type=email name=e></main>",
    ],
)
async def test_a_sign_in_in_a_dialog_or_form_footer_is_still_a_login_wall(
    page: Page, html: str
) -> None:
    await page.set_content(html)
    assert await GenericAdapter().detect_blockers(page) == [
        "the form wants a login or a new account"
    ]


@pytest.mark.browser
async def test_a_sign_in_in_the_page_footer_over_a_main_field_is_no_login_wall(
    page: Page,
) -> None:
    await page.set_content(
        "<main><input type=email name=e></main><footer><a href=/login>Log in</a></footer>"
    )
    assert await GenericAdapter().detect_blockers(page) == []


@pytest.mark.browser
async def test_a_newsletter_in_an_in_form_footer_is_still_read(page: Page) -> None:
    await page.set_content(
        "<form><label>Name <input name=name></label>"
        "<footer><label>Email <input type=email name=email></label></footer>"
        "<button type=submit>Submit</button></form>"
    )
    labels = [f.label for f in await GenericAdapter(pace=no_pause).fields(page)]
    assert labels == ["Name", "Email"]


@pytest.mark.browser
async def test_workday_submits_nothing_from_its_sign_in_page(page: Page, ats: MockATS) -> None:
    await page.goto(ats.url("login_wall"))
    adapter = WorkdayAdapter(pace=no_pause)
    assert await adapter.fields(page) == []
    result = await adapter.submit(page)
    assert (result.clicked, result.blocker) == (False, NOT_AT_REVIEW)
    assert ats.submissions == []


@pytest.mark.browser
async def test_generic_submits_through_a_single_clear_button(page: Page, ats: MockATS) -> None:
    adapter = GenericAdapter(pace=no_pause)
    await adapter.open(page, ats.url("ashby"))
    await page.fill("#_systemfield_name", "Jordan Rivera")
    result = await adapter.submit(page)
    assert result.confirmed
    assert ats.last("ashby").value("_systemfield_name") == "Jordan Rivera"


@pytest.mark.browser
@pytest.mark.parametrize(
    "buttons",
    [
        '<button type="submit">Save draft</button><button type="submit">Submit</button>',
        '<button type="button">Next</button>',
    ],
)
async def test_generic_leaves_an_unclear_submit_to_a_person(
    page: Page, ats: MockATS, buttons: str
) -> None:
    await page.set_content(
        f'<form action="{ats.url("submit/careers")}" method="post">'
        f"<label>Name <input name=name></label>{buttons}</form>"
    )
    result = await GenericAdapter(pace=no_pause).submit(page)
    assert not result.clicked
    assert result.blocker is not None
    assert result.blocker.startswith("no single clear submit button")
    assert ats.submissions == []


@pytest.mark.browser
async def test_submit_without_a_confirmation_is_not_confirmed(page: Page, ats: MockATS) -> None:
    await page.set_content('<form onsubmit="return false"><input name=q><button>Submit</button>')
    result = await GenericAdapter(pace=no_pause, submit_timeout_s=0.5).submit(page)
    assert result.clicked
    assert not result.confirmed


@pytest.mark.browser
async def test_a_captcha_after_the_click_is_reported(page: Page, ats: MockATS) -> None:
    await page.set_content(
        "<form onsubmit=\"document.body.insertAdjacentHTML('beforeend',"
        " '<div class=g-recaptcha style=height:80px>pick the buses</div>'); return false\">"
        "<input name=q><button>Submit</button></form>"
    )
    result = await GenericAdapter(pace=no_pause, submit_timeout_s=0.5).submit(page)
    assert result.clicked
    assert not result.confirmed
    assert result.blocker == CAPTCHA_AFTER_SUBMIT


_RECAPTCHA = "<div class=g-recaptcha style=height:80px>pick the buses</div>"


async def _serve_form(page: Page, onsubmit: str) -> None:
    async def form_page(route: Route) -> None:
        await route.fulfill(
            content_type="text/html",
            body=(f'<form onsubmit="{onsubmit}"><input name=q><button>Submit</button></form>'),
        )

    await page.route("https://jobs.acme-robotics.example/**", form_page)
    await page.goto("https://jobs.acme-robotics.example/apply")


@pytest.mark.browser
async def test_a_captcha_that_keeps_the_form_reports_it_held(page: Page, ats: MockATS) -> None:
    await _serve_form(
        page,
        "document.body.insertAdjacentHTML('beforeend', '" + _RECAPTCHA + "'); return false",
    )
    result = await GenericAdapter(pace=no_pause, submit_timeout_s=0.5).submit(page)
    assert result.blocker == CAPTCHA_AFTER_SUBMIT
    assert result.form_held


@pytest.mark.browser
async def test_a_captcha_after_the_form_is_gone_is_not_held(page: Page, ats: MockATS) -> None:
    await _serve_form(page, "document.body.innerHTML = '" + _RECAPTCHA + "'; return false")
    result = await GenericAdapter(pace=no_pause, submit_timeout_s=0.5).submit(page)
    assert result.blocker == CAPTCHA_AFTER_SUBMIT
    assert not result.form_held


@pytest.mark.browser
async def test_a_captcha_after_the_url_changes_is_not_held(page: Page, ats: MockATS) -> None:
    await _serve_form(
        page,
        "history.pushState({}, '', '/next');"
        " document.body.insertAdjacentHTML('beforeend', '" + _RECAPTCHA + "'); return false",
    )
    result = await GenericAdapter(pace=no_pause, submit_timeout_s=0.5).submit(page)
    assert result.blocker == CAPTCHA_AFTER_SUBMIT
    assert not result.form_held


# Ashby draws no <form>: under its invisible reCAPTCHA the submit button goes disabled with a
# spinner, the inputs lock, the URL stays put, and the image challenge shows over the form.
_ASHBY_CAPTCHA = """
const button = document.querySelector('.ashby-application-form-submit-button');
button.addEventListener('click', (event) => {
  event.preventDefault();
  event.stopImmediatePropagation();
  document.querySelectorAll('#form input').forEach((input) => { input.disabled = true; });
  button.disabled = true;
  button.classList.add('_loading');
  document.body.insertAdjacentHTML('beforeend',
    '<iframe src="https://www.recaptcha.net/recaptcha/enterprise/bframe?k=test"'
    + ' style="width:400px;height:580px"></iframe>');
}, true);
"""


@pytest.mark.browser
async def test_ashby_captcha_after_submit_holds_the_form(page: Page, ats: MockATS) -> None:
    async def empty(route: Route) -> None:
        await route.fulfill(content_type="text/html", body="")

    await page.route("https://www.recaptcha.net/**", empty)
    adapter = AshbyAdapter(pace=no_pause, submit_timeout_s=0.5)
    await adapter.open(page, ats.url("ashby"))
    await page.fill("#_systemfield_name", "Jordan Rivera")
    await page.evaluate(_ASHBY_CAPTCHA)
    before = page.url

    result = await adapter.submit(page)

    assert result.clicked
    assert result.blocker == CAPTCHA_AFTER_SUBMIT
    assert result.form_held
    assert page.url == before
    assert ats.submissions == []


@pytest.mark.browser
async def test_generic_open_follows_a_lone_apply_link(page: Page, ats: MockATS) -> None:
    async def careers(route: Route) -> None:
        await route.fulfill(
            content_type="text/html",
            body=f'<h1>Platform Engineer</h1><a href="{ats.url("ashby")}">Apply now</a>',
        )

    await page.route("https://careers.acme-robotics.example/**", careers)
    await GenericAdapter(pace=no_pause).open(page, "https://careers.acme-robotics.example/jobs/1")
    assert page.url == ats.url("ashby")


@pytest.mark.browser
async def test_generic_skips_a_careers_site_search_and_job_alert_capture(
    page: Page, ats: MockATS
) -> None:
    url = ats.capture_pages("successfactors-job-alert-widget")[0]
    await GenericAdapter(pace=no_pause).open(page, url)
    assert await GenericAdapter(pace=no_pause).fields(page) == []
    assert await page.locator("[data-teky-apply]").count() == 0
    assert page.url == url


@pytest.mark.browser
async def test_a_successfactors_page_for_a_posting_no_longer_posted_is_closed(
    page: Page, ats: MockATS
) -> None:
    url = ats.capture_pages("successfactors-posting-closed")[0]
    adapter = GenericAdapter(pace=no_pause)
    await adapter.open(page, url)
    assert await adapter.detect_blockers(page) == [POSTING_CLOSED]
    assert await adapter.fields(page) == []


@pytest.mark.browser
async def test_an_eightfold_closed_posting_with_a_header_sign_in_is_closed_not_a_login_wall(
    page: Page, ats: MockATS
) -> None:
    url = ats.capture_pages("eightfold-posting-closed-header-sign-in")[0]
    adapter = EightfoldAdapter(pace=no_pause)
    await adapter.open(page, url)
    assert await adapter.detect_blockers(page) == [POSTING_CLOSED]
    assert await adapter.fields(page) == []


@pytest.mark.browser
@pytest.mark.parametrize("button", ["Create a Job Alert", "Sign up for job alerts", "Get notified"])
async def test_a_job_alert_sign_up_is_not_read_as_a_form(page: Page, button: str) -> None:
    await page.set_content(
        "<div><label>Email <input type=email name=email></label>"
        f"<button>{button}</button><button aria-label=Close>&times;</button></div>"
    )
    assert await GenericAdapter(pace=no_pause).fields(page) == []


@pytest.mark.browser
async def test_a_job_alert_opt_in_inside_an_application_form_is_still_read(
    page: Page, ats: MockATS
) -> None:
    await page.set_content(
        "<form><label>Name <input name=name></label>"
        "<label><input type=checkbox name=alerts> Email me job alerts</label>"
        "<button type=submit>Submit</button></form>"
    )
    labels = [f.label for f in await GenericAdapter(pace=no_pause).fields(page)]
    assert labels == ["Name", "Email me job alerts"]


@pytest.mark.browser
async def test_generic_open_follows_an_apply_link_beside_a_site_search(
    page: Page, ats: MockATS
) -> None:
    async def careers(route: Route) -> None:
        await route.fulfill(
            content_type="text/html",
            body='<form role=search action="/search"><input name=q></form>'
            f'<h1>Platform Engineer</h1><a href="{ats.url("ashby")}">Apply</a>',
        )

    await page.route("https://careers.acme-robotics.example/**", careers)
    await GenericAdapter(pace=no_pause).open(page, "https://careers.acme-robotics.example/jobs/1")
    assert page.url == ats.url("ashby")


@pytest.mark.browser
async def test_generic_open_follows_an_apply_link_repeated_down_the_posting(
    page: Page, ats: MockATS
) -> None:
    link = f'<a href="{ats.url("ashby")}">Apply now</a>'

    async def careers(route: Route) -> None:
        await route.fulfill(
            content_type="text/html", body=f"<h1>Platform Engineer</h1>{link}<p>About</p>{link}"
        )

    await page.route("https://careers.acme-robotics.example/**", careers)
    await GenericAdapter(pace=no_pause).open(page, "https://careers.acme-robotics.example/jobs/1")
    assert page.url == ats.url("ashby")


@pytest.mark.browser
async def test_generic_open_leaves_apply_links_that_go_to_different_places(
    page: Page, ats: MockATS
) -> None:
    async def careers(route: Route) -> None:
        await route.fulfill(
            content_type="text/html",
            body=f'<h1>Platform Engineer</h1><a href="{ats.url("ashby")}">Apply</a>'
            f'<a href="{ats.url("greenhouse")}">Apply</a>',
        )

    await page.route("https://careers.acme-robotics.example/**", careers)
    await GenericAdapter(pace=no_pause).open(page, "https://careers.acme-robotics.example/jobs/1")
    assert page.url == "https://careers.acme-robotics.example/jobs/1"


@pytest.mark.browser
async def test_lever_opens_the_apply_page(page: Page) -> None:
    async def lever(route: Route) -> None:
        await route.fulfill(content_type="text/html", body=(PAGES / "lever.html").read_text())

    await page.route("https://jobs.lever.co/acme/8f1e2d3c/apply", lever)
    await page.route("https://jobs.lever.co/lever.js", lambda r: r.fulfill(path=PAGES / "lever.js"))
    await LeverAdapter(pace=no_pause).open(page, "https://jobs.lever.co/acme/8f1e2d3c")
    assert page.url == "https://jobs.lever.co/acme/8f1e2d3c/apply"
    assert await page.locator("#btn-submit").is_visible()


def serve(page_name: str) -> Callable[[Route], Awaitable[None]]:
    async def handler(route: Route) -> None:
        await route.fulfill(content_type="text/html", body=(PAGES / page_name).read_text())

    return handler


@pytest.mark.browser
async def test_ashby_goes_straight_to_the_application_tab(page: Page) -> None:
    overview = serve("ashby_overview.html")
    requested: list[str] = []
    page.on("request", lambda request: requested.append(request.url))
    await page.route("https://jobs.ashbyhq.com/acme/5e6f7081", overview)
    await page.route("https://jobs.ashbyhq.com/acme/5e6f7081/application", serve("ashby.html"))

    await AshbyAdapter(pace=no_pause).open(page, "https://jobs.ashbyhq.com/acme/5e6f7081")
    assert page.url == "https://jobs.ashbyhq.com/acme/5e6f7081/application"
    assert "https://jobs.ashbyhq.com/acme/5e6f7081" not in requested
    labels = [f.label for f in await AshbyAdapter().fields(page)]
    assert labels[:2] == ["Name", "Email"]
    assert "Autofill from resume" not in labels


@pytest.mark.browser
async def test_ashby_skips_the_autofill_pane_capture(page: Page, ats: MockATS) -> None:
    await page.goto(ats.capture_pages("ashby-autofill-pane")[0])
    labels = [f.label for f in await AshbyAdapter(pace=no_pause).fields(page)]
    assert "Autofill from resume" not in labels
    assert labels[:3] == ["Name", "Email", "Resume"]


@pytest.mark.browser
async def test_ashby_yes_no_clearance_question_is_a_radio_the_profile_answers(
    page: Page, ats: MockATS, profile: Profile
) -> None:
    await page.goto(ats.capture_pages("ashby-clearance-yesno")[0])
    fields = await AshbyAdapter(pace=no_pause).fields(page)
    (clearance,) = [f for f in fields if f.label == "Do you have a TS SCI w/ Poly Clearance?"]
    assert clearance.kind == "radio"
    assert clearance.options == ["Yes", "No"]

    auth = profile.work_authorization.model_copy(update={"clearance": "willing"})
    result = deterministic_answer(
        clearance, profile.model_copy(update={"work_authorization": auth})
    )
    assert isinstance(result, Answer)
    assert result.value == "No"


@pytest.mark.browser
async def test_ashby_relative_of_current_employee_takes_the_saved_relatives_answer(
    page: Page, ats: MockATS
) -> None:
    await page.goto(ats.capture_pages("ashby-relative-of-current-employee")[0])
    fields = await AshbyAdapter(pace=no_pause).fields(page)
    (relative,) = [f for f in fields if f.label == "Are you a relative of a current Acme employee?"]
    assert (relative.kind, relative.required) == ("radio", True)
    assert relative.options == ["Yes", "No"]

    saved = BankAnswer(
        patterns=list(BY_ID["relatives"].patterns),
        answer="No",
        kind="choice",
        question="relatives",
    )
    result = bank_answer(relative, [saved], "Acme")
    assert isinstance(result, Answer)
    assert (result.value, result.source) == ("No", "answer_bank")


@pytest.mark.browser
async def test_ashby_terms_of_use_read_ack_answers_yes_behind_the_switch(
    page: Page, ats: MockATS
) -> None:
    await page.goto(ats.capture_pages("ashby-terms-of-use-read-ack")[0])
    fields = await AshbyAdapter(pace=no_pause).fields(page)
    (terms,) = [f for f in fields if f.label == "Terms of Use & Privacy Agreement"]
    assert (terms.kind, terms.required) == ("radio", True)
    assert terms.options == ["Yes", "No"]
    assert "I confirm that I have read and understand" in (terms.help_text or "")
    result = terms_read_ack_answer(terms, "Acme")
    assert isinstance(result, Answer)
    assert result.value == "Yes"


CLEARANCE_QUESTION = "What is your current U.S. security clearance status?"


@pytest.mark.browser
async def test_ashby_checkbox_group_with_named_boxes_is_one_question(
    page: Page, ats: MockATS
) -> None:
    await page.goto(ats.capture_pages("ashby-clearance-checkbox-group")[0])
    fields = await AshbyAdapter(pace=no_pause).fields(page)
    labels = [f.label for f in fields]
    assert labels.count(CLEARANCE_QUESTION) == 1
    assert "None" not in labels
    (clearance,) = [f for f in fields if f.label == CLEARANCE_QUESTION]
    assert (clearance.kind, clearance.required) == ("checkbox", True)
    assert clearance.options == ["None", "Confidential", "Secret", "Top Secret", "Top Secret/SCI"]
    assert len(clearance.option_keys) == 5
    assert await page.locator(clearance.key).count() == 5
    # The page load's UUID differs on every visit, so a key holding it would never match again.
    assert "c094c385" not in clearance.key
    assert (
        clearance.key
        == '[data-field-path="39be1323-c62a-4d9f-bbac-2ef672600eed"] input[type=checkbox]'
    )


@pytest.mark.browser
async def test_ashby_checkbox_group_fills_the_chosen_option(page: Page, ats: MockATS) -> None:
    await page.goto(ats.capture_pages("ashby-clearance-checkbox-group")[0])
    adapter = AshbyAdapter(pace=no_pause)
    (clearance,) = [f for f in await adapter.fields(page) if f.label == CLEARANCE_QUESTION]
    report = await adapter.fill(page, [answer(clearance.key, ["None"])], Documents())
    assert report.ok, report.mismatches
    boxes = page.locator(clearance.key)
    assert await boxes.evaluate_all("boxes => boxes.map(b => b.checked)") == [
        True,
        False,
        False,
        False,
        False,
    ]


@pytest.mark.browser
async def test_ashby_source_checkbox_group_picks_the_company_site(
    page: Page, ats: MockATS, profile: Profile
) -> None:
    await page.goto(ats.capture_pages("ashby-source-checkbox-group")[0])
    adapter = AshbyAdapter(pace=no_pause)
    (source,) = [
        f
        for f in await adapter.fields(page)
        if f.label == "How did you hear about this job opportunity?"
    ]
    assert (source.kind, source.required, len(source.options)) == ("checkbox", True, 10)
    job = JobContext(title="SWE", company="Acme", description="", platforms=("ashby",))
    sheet = await map_answers([source], profile, job=job)
    (picked,) = sheet.answers
    assert (picked.value, picked.source) == (["Acme Website"], "default")

    report = await adapter.fill(page, [picked], Documents())
    assert report.ok, report.mismatches
    checked = await page.locator(source.key).evaluate_all("boxes => boxes.map(b => b.checked)")
    assert checked == [False, False, True] + [False] * 7


@pytest.mark.browser
async def test_ashby_current_or_most_recent_employer_capture(
    page: Page, ats: MockATS, profile: Profile, master: MasterResume, documents: Documents
) -> None:
    await page.goto(ats.capture_pages("ashby-current-or-most-recent-employer")[0])
    adapter = AshbyAdapter(pace=no_pause)
    (employer,) = [
        f for f in await adapter.fields(page) if f.label == "Current or Most Recent Employer"
    ]
    assert (employer.kind, employer.required) == ("text", True)
    job = JobContext(title="SWE", company="Acme", description="", platforms=("ashby",))
    sheet = await map_answers([employer], profile, master=master, job=job)
    (picked,) = sheet.answers
    assert picked.value == "Northfield State University, Systems Lab"

    report = await adapter.fill(page, [picked], documents)
    assert report.ok, report.mismatches
    assert (
        await page.locator(employer.key).input_value() == "Northfield State University, Systems Lab"
    )


@pytest.mark.browser
async def test_ashby_start_date_relative_weeks_capture(
    page: Page, ats: MockATS, profile: Profile, documents: Documents
) -> None:
    await page.goto(ats.capture_pages("ashby-start-date-relative-weeks")[0])
    adapter = AshbyAdapter(pace=no_pause)
    (start,) = [
        f for f in await adapter.fields(page) if "earliest you would be available" in f.label
    ]
    assert (start.kind, start.required) == ("radio", True)
    assert start.options == ["One week", "Two weeks", "Three weeks", "One month", "One month +"]

    far = profile.model_copy(update={"earliest_start": date.today() + timedelta(days=170)})
    (picked,) = (await map_answers([start], far)).answers
    assert (picked.value, picked.source) == ("One month +", "profile")
    report = await adapter.fill(page, [picked], documents)
    assert report.ok, report.mismatches
    checked = await page.locator("input[type=radio]").evaluate_all(
        "radios => radios.map(r => r.checked)"
    )
    assert checked == [False] * 4 + [True]

    near = profile.model_copy(update={"earliest_start": date.today() + timedelta(days=10)})
    assert (await map_answers([start], near)).answers == []


@pytest.mark.browser
async def test_ashby_fully_onsite_question_picks_open_to_relocation(
    page: Page, ats: MockATS, profile: Profile
) -> None:
    await page.goto(ats.capture_pages("ashby-onsite-relocation")[0])
    fields = await AshbyAdapter(pace=no_pause).fields(page)
    (onsite,) = [f for f in fields if "fully onsite" in f.label]
    assert onsite.kind == "radio"
    assert onsite.options == ["Yes", "No", "Open to Relocation"]

    willing = profile.model_copy(update={"willing_to_relocate": True})
    sheet = await map_answers([onsite], willing)
    (answer,) = sheet.answers
    assert answer.value == "Open to Relocation"
    assert answer.source == "profile"

    unwilling = profile.model_copy(update={"willing_to_relocate": False})
    assert (await map_answers([onsite], unwilling)).answers == []

    saved = BankAnswer(
        patterns=list(BY_ID["onsite"].patterns), answer="Yes", kind="choice", question="onsite"
    )
    banked = willing.model_copy(update={"answer_bank": [saved]})
    (answer,) = (await map_answers([onsite], banked)).answers
    assert answer.value == "Yes"


@pytest.mark.browser
async def test_ashby_sponsorship_statement_options_pick_the_no_line(
    page: Page, ats: MockATS, profile: Profile
) -> None:
    await page.goto(ats.capture_pages("ashby-sponsorship-statement-options")[0])
    fields = await AshbyAdapter(pace=no_pause).fields(page)
    (sponsorship,) = [f for f in fields if "visa sponsorship" in f.label]
    assert sponsorship.kind == "radio"
    assert len(sponsorship.options) == 2

    sheet = await map_answers([sponsorship], profile)
    (answer,) = sheet.answers
    assert (
        answer.value
        == "No, I do not require sponsorship to work in the country where this role is located"
    )
    assert answer.source == "profile"


@pytest.mark.browser
async def test_ashby_open_to_travel_answers_from_travel_preference(
    page: Page, ats: MockATS, profile: Profile, documents: Documents
) -> None:
    await page.goto(ats.capture_pages("ashby-open-to-travel")[0])
    adapter = AshbyAdapter(pace=no_pause)
    fields = await adapter.fields(page)
    (travel,) = [f for f in fields if f.label == "Are you open to travel?"]
    assert travel.kind == "radio"
    assert travel.required
    assert travel.options == ["Yes", "No"]

    (yes,) = (await map_answers([travel], profile, travel_ok=True)).answers
    assert yes.value == "Yes"
    (no,) = (await map_answers([travel], profile, travel_ok=False)).answers
    assert no.value == "No"
    unset = await map_answers([travel], profile, travel_ok=None)
    assert unset.answers == []
    assert [u.field_key for u in unset.unanswered] == [travel.key]

    report = await adapter.fill(page, [yes], documents, fields=[travel])
    assert report.ok, report.fields[0].error
    pressed = page.locator("[data-field-path] button[data-option='yes']").first
    assert await pressed.get_attribute("aria-pressed") == "true"


@pytest.mark.browser
async def test_ashby_date_picker_keeps_the_day_of_an_iso_answer(
    page: Page, ats: MockATS, documents: Documents
) -> None:
    await page.goto(ats.capture_pages("ashby-date-picker-iso")[0])
    adapter = AshbyAdapter(pace=no_pause)
    fields = await adapter.fields(page)
    (field,) = [f for f in fields if f.label == "When are you available for full time work?"]
    assert field.kind == "text"

    report = await adapter.fill(page, [answer(field.key, "2026-06-01")], documents, fields=[field])
    assert report.fields[0].ok, report.fields[0].error
    assert await page.locator(field.key).input_value() == "06/01/2026"


@pytest.mark.browser
async def test_ashby_reads_a_required_cover_letter_upload_as_a_file_field(
    page: Page, ats: MockATS, tmp_path: Path
) -> None:
    await page.goto(ats.capture_pages("ashby-required-cover-letter-file")[0])
    adapter = AshbyAdapter(pace=no_pause)
    fields = await adapter.fields(page)
    (cover,) = [f for f in fields if f.label == "Cover Letter"]
    assert cover.kind == "file"
    assert cover.required

    letter = tmp_path / "letter.pdf"
    letter.write_bytes(b"%PDF-1.4")
    given = Answer(
        field_key=cover.key,
        value=FileRef(kind="cover_letter", path=letter),
        source="llm",
        confidence=0.6,
    )
    report = await adapter.fill(page, [given], Documents(), fields=[cover])
    assert report.fields[0].ok, report.fields[0].error


@pytest.mark.browser
async def test_ashby_reads_an_optional_other_link_box_as_text(page: Page, ats: MockATS) -> None:
    await page.goto(ats.capture_pages("ashby-other-link")[0])
    fields = await AshbyAdapter(pace=no_pause).fields(page)
    (other,) = [f for f in fields if f.label == "Other"]
    assert other.kind == "text"
    assert not other.required


@pytest.mark.browser
async def test_ashby_reads_a_starred_preferred_or_optional_label_as_not_required(
    page: Page, ats: MockATS
) -> None:
    await page.goto(ats.capture_pages("ashby-preferred-optional-label")[0])
    fields = await AshbyAdapter(pace=no_pause).fields(page)
    (name,) = [f for f in fields if f.label.startswith("Name")]
    (linkedin,) = [f for f in fields if f.label.startswith("LinkedIn Profile")]
    (links,) = [f for f in fields if f.label.startswith("Additional links")]
    assert name.required
    assert [(f.kind, f.required) for f in (linkedin, links)] == [("url", False)] * 2


@pytest.mark.browser
async def test_ashby_school_is_taken_by_the_name_its_row_shows_capture(
    page: Page, ats: MockATS, documents: Documents
) -> None:
    # Each row also gives the school's country and web address: "Lakemont Tech", "United
    # States", "lakemont.edu". The full name typed first lists it under its short name.
    await page.goto(ats.capture_pages("ashby-education-history")[0])
    adapter = AshbyAdapter(pace=no_pause)
    (school,) = [f for f in await adapter.fields(page) if f.label == "School"]
    assert (school.kind, school.required, school.options) == ("combobox", True, [])
    known = answer(school.key, "Lakemont Institute of Technology").model_copy(
        update={"aliases": ["Lakemont Tech"], "exact_name": True}
    )
    report = await adapter.fill(page, [known], documents, fields=[school])
    assert outcome(report) == {school.key: ("Lakemont Tech", True)}
    assert await page.evaluate("window.__picked.domain") == "lakemont.edu"


@pytest.mark.browser
@pytest.mark.parametrize("twin", ["true", "'punct'"])
async def test_ashby_school_name_two_rows_share_is_left_to_him_capture(
    page: Page, ats: MockATS, documents: Documents, twin: str
) -> None:
    # Names matched alike count as one name, even spelled with other punctuation.
    await page.goto(ats.capture_pages("ashby-education-history")[0])
    await page.evaluate(f"window.__twin = {twin}")
    adapter = AshbyAdapter(pace=no_pause)
    (school,) = [f for f in await adapter.fields(page) if f.label == "School"]
    known = answer(school.key, "Lakemont Institute of Technology").model_copy(
        update={"aliases": ["Lakemont Tech"], "exact_name": True}
    )
    (filled,) = (await adapter.fill(page, [known], documents, fields=[school])).fields
    assert not filled.ok
    assert filled.error == ("no row is named 'Lakemont Institute of Technology' or 'Lakemont Tech'")
    assert await page.evaluate("window.__picked ?? null") is None


@pytest.mark.browser
async def test_ashby_end_date_is_left_blank_while_still_student_is_ticked_capture(
    page: Page, ats: MockATS, profile: Profile, master: MasterResume, documents: Documents
) -> None:
    # Ticking Still Student? empties End Date and turns it off, so a date put there first
    # reads back blank.
    await page.goto(ats.capture_pages("ashby-education-history")[0])
    adapter = AshbyAdapter(pace=no_pause)
    fields = await adapter.fields(page)
    (still,) = [f for f in fields if f.label == "Still Student?"]
    ends = [f for f in fields if "_systemfield_education_history-endDate" in f.key]
    assert [f.kind for f in ends] == ["select", "select"]

    def drafted(ticked: list[str]) -> FakeLLM:
        drafts = [
            DraftAnswer(field_key=still.key, value=ticked, confidence=0.9, rationale="still there"),
            DraftAnswer(field_key=ends[0].key, value="May", confidence=0.9, rationale="expected"),
            DraftAnswer(field_key=ends[1].key, value="2027", confidence=0.9, rationale="expected"),
        ]
        return FakeLLM({"DraftAnswers": [DraftAnswers(answers=drafts)]})

    asked = [*ends, still]
    kept = await map_answers(asked, profile, master=master, llm=drafted([]), model="smart")
    assert [a.field_key for a in kept.answers] == [e.key for e in ends]

    sheet = await map_answers(
        asked, profile, master=master, llm=drafted(["Still Student?"]), model="smart"
    )
    assert [(a.field_key, a.value) for a in sheet.answers] == [(still.key, ["Still Student?"])]
    assert {u.field_key: u.reason for u in sheet.unanswered} == {
        e.key: "Ashby turns End Date off while Still Student? is ticked" for e in ends
    }
    report = await adapter.fill(page, sheet.answers, documents, fields=fields)
    assert report.ok, report.mismatches
    end_selects = page.locator("#_systemfield_education_history-endDate select")
    assert await end_selects.evaluate_all("ss => ss.map(s => [s.value, s.disabled])") == [
        ["", True],
        ["", True],
    ]


@pytest.mark.browser
async def test_a_plain_text_box_keeps_an_iso_date_as_written(
    page: Page, documents: Documents
) -> None:
    await page.set_content("<label for=start>Start date (YYYY-MM-DD)</label><input id=start>")
    start = FormField(key="#start", label="Start date (YYYY-MM-DD)", kind="text")
    adapter = GenericAdapter(pace=no_pause)
    report = await adapter.fill(page, [answer("#start", "2026-06-01")], documents, fields=[start])
    assert report.fields[0].ok, report.fields[0].error
    assert await page.locator("#start").input_value() == "2026-06-01"


@pytest.mark.browser
async def test_a_date_picker_may_show_the_day_back_in_its_own_format(
    page: Page, documents: Documents
) -> None:
    # A picker set to M/d/yyyy that reads whatever it is given as a local day.
    await page.set_content(
        "<label for=start>Start date</label>"
        "<div class=react-datepicker__input-container><input id=start type=text></div>"
        "<script>const box = document.getElementById('start');"
        "box.addEventListener('input', () => {"
        "  const d = new Date(box.value.trim()); if (Number.isNaN(d.getTime())) return;"
        "  box.value = `${d.getMonth() + 1}/${d.getDate()}/${d.getFullYear()}`; });"
        "</script>"
    )
    start = FormField(key="#start", label="Start date", kind="text")
    adapter = GenericAdapter(pace=no_pause)
    report = await adapter.fill(page, [answer("#start", "2026-06-01")], documents, fields=[start])
    assert report.fields[0].ok, report.fields[0].error
    assert await page.locator("#start").input_value() == "6/1/2026"


@pytest.mark.browser
async def test_ashby_follows_the_application_tab_from_the_overview(page: Page) -> None:
    # An Ashby board on the company's own domain, where the address can't be rewritten.
    posting = "https://careers.acme-robotics.example/jobs/5e6f7081"
    await page.route(posting, serve("ashby_overview.html"))
    await page.route(f"{posting}/application", serve("ashby.html"))

    await AshbyAdapter(pace=no_pause).open(page, posting)
    assert page.url == f"{posting}/application"
    assert await page.locator(".ashby-application-form-submit-button").is_visible()


@pytest.mark.browser
async def test_ashby_says_when_a_posting_is_gone(page: Page) -> None:
    await page.route(
        "https://jobs.ashbyhq.com/acme/0badf00d/application", serve("ashby_closed.html")
    )
    adapter = AshbyAdapter(pace=no_pause)
    await adapter.open(page, "https://jobs.ashbyhq.com/acme/0badf00d")
    assert await adapter.detect_blockers(page) == [POSTING_CLOSED]
    assert await adapter.fields(page) == []


@pytest.mark.parametrize(
    ("text", "closed"),
    [
        ("Job not found", True),
        ("This job is no longer accepting applications.", True),
        ("Overview\nThe position has been filled.\nBack to jobs", True),
        ("The job you are looking for is no longer open.", True),
        ("The position you\u2019re looking for is no longer available", True),
        ("Thank you for your interest. This position is no longer posted at this time.", True),
        ("The job you are looking for is no longer posted", True),
        (
            "If a role is no longer posted on our site, our recruiters can still tell you about "
            "the next one and keep your resume on file for later.",
            False,
        ),
        (
            "If the job you are looking for is no longer open, tell the recruiter you want to be "
            "kept in mind for the next one, and we will do that for you.",
            False,
        ),
        ("We are not accepting applications from third-party recruiters.", False),
        (
            "Every applicant hears back from a person on our recruiting team, and if the job is "
            "no longer available we tell you why within a week.",
            False,
        ),
    ],
)
def test_closed_wording_is_a_message_of_its_own(text: str, closed: bool) -> None:
    assert bool(CLOSED_POSTING.search(text)) is closed


@pytest.mark.browser
async def test_closed_wording_beside_a_form_is_not_a_blocker(page: Page) -> None:
    await page.set_content(
        "<p>Our Denver role is no longer accepting applications.</p>"
        "<form><label>Name <input name=name></label><button>Submit</button></form>"
    )
    assert await GenericAdapter().detect_blockers(page) == []


@pytest.mark.browser
async def test_a_session_refuses_blocked_platforms_and_keeps_evidence(
    browser: Browser, ats: MockATS, tmp_path: Path
) -> None:
    async with application_session(browser, tmp_path, "app-1", allowed_hosts=LOCAL) as session:
        session.page.set_default_timeout(5000)
        # The route stops a direct visit; only the context's proxy sees a redirect hop.
        for url, error in (
            ("https://www.linkedin.com/jobs/view/123", "ERR_BLOCKED_BY_CLIENT"),
            (
                ats.url("redirect?to=http://www.indeed.com:65534/viewjob"),
                "ERR_SOCKS_CONNECTION_FAILED",
            ),
        ):
            # Otherwise the wait below would see the previous attempt's error page.
            await session.page.goto("about:blank")
            with pytest.raises(PlaywrightError, match=error):
                await session.page.goto(url)
            # Chromium swaps in its error page right after; a goto racing it gets interrupted.
            await session.page.wait_for_url(lambda u: u.startswith("chrome-error:"))
        await session.page.goto(ats.url("greenhouse"))
        shot = await session.screenshot("Filled form")

    assert session.blocked == [
        "https://www.linkedin.com/jobs/view/123",
        "http://www.indeed.com:65534/viewjob",
    ]
    assert shot == tmp_path / "applications" / "app-1" / "01-filled-form.png"
    assert shot.read_bytes().startswith(b"\x89PNG")
    [trace] = session.traces
    assert re.fullmatch(r"trace-run-\d{8}T\d{12}Z\.zip", trace.name)
    assert trace.stat().st_size > 0


@pytest.mark.browser
@pytest.mark.parametrize(
    "form",
    [
        # Only a select, so nothing for the "has a form" check to see, and an Apply button that
        # is the form's own submit.
        "<select name=source><option>Referral</option><option>Other</option></select>"
        "<button>Apply</button>",
        '<div role=combobox aria-label="Source"></div><button type=submit>Apply now</button>',
    ],
)
async def test_opening_never_submits_the_form(page: Page, ats: MockATS, form: str) -> None:
    body = f'<h1>Platform Engineer</h1><form action="{ats.url("submit/careers")}" method="post">'
    body += f"{form}</form>"

    async def careers(route: Route) -> None:
        await route.fulfill(content_type="text/html", body=body)

    await page.route("https://careers.acme-robotics.example/**", careers)
    await GenericAdapter(pace=no_pause).open(page, "https://careers.acme-robotics.example/jobs/1")
    assert ats.submissions == []
    assert page.url == "https://careers.acme-robotics.example/jobs/1"


@pytest.mark.browser
async def test_opening_clicks_an_apply_button_that_only_reveals_the_form(
    page: Page, ats: MockATS
) -> None:
    await page.set_content(
        "<h1>Platform Engineer</h1>"
        "<button onclick=\"document.querySelector('form').hidden = false\">Apply</button>"
        f'<form hidden action="{ats.url("submit/careers")}" method="post">'
        "<label>Name <input name=name></label><button>Submit</button></form>"
    )
    await GenericAdapter(pace=no_pause)._follow_apply(page)
    assert await page.locator("input[name=name]").is_visible()
    assert ats.submissions == []


@pytest.mark.browser
async def test_opening_clicks_apply_past_a_header_search_form_without_a_search_type(
    page: Page, ats: MockATS
) -> None:
    await page.set_content(
        '<form method=get action="/search"><input type=text name=q placeholder=Search></form>'
        "<h1>Platform Engineer</h1>"
        "<button onclick=\"document.querySelector('#apply').hidden = false\">Apply</button>"
        f'<form id=apply hidden action="{ats.url("submit/careers")}" method="post">'
        "<label>Name <input name=name></label><button>Submit</button></form>"
    )
    await GenericAdapter(pace=no_pause)._follow_apply(page)
    assert await page.locator("input[name=name]").is_visible()
    assert ats.submissions == []


@pytest.mark.browser
async def test_opening_clicks_apply_past_a_header_search_form_to_a_jobsearch_path(
    page: Page, ats: MockATS
) -> None:
    await page.set_content(
        '<form method=get action="/jobsearch"><input name=q placeholder="Search jobs"></form>'
        "<h1>Platform Engineer</h1>"
        "<button onclick=\"document.querySelector('#apply').hidden = false\">Apply</button>"
        f'<form id=apply hidden action="{ats.url("submit/careers")}" method="post">'
        "<label>Name <input name=name></label><button>Submit</button></form>"
    )
    await GenericAdapter(pace=no_pause)._follow_apply(page)
    assert await page.locator("input[name=name]").is_visible()
    assert ats.submissions == []


@pytest.mark.browser
async def test_a_one_box_form_posting_to_its_own_page_under_a_search_path_is_still_read(
    page: Page,
) -> None:
    body = (
        '<form action="#"><label>Full name <input name=name></label><button>Next</button></form>'
        "<h1>Platform Engineer</h1>"
        '<button onclick="window.pressed = true">Apply</button>'
    )

    async def careers(route: Route) -> None:
        await route.fulfill(content_type="text/html", body=body)

    await page.route("https://careers.acme-robotics.example/**", careers)
    adapter = GenericAdapter(pace=no_pause)
    await adapter.open(page, "https://careers.acme-robotics.example/search/jobs/1")
    assert await page.evaluate("window.pressed") is None
    assert "Full name" in [f.label for f in await adapter.fields(page)]


@pytest.mark.browser
async def test_a_one_box_form_without_an_action_on_a_research_page_is_still_read(
    page: Page,
) -> None:
    body = (
        "<form><label>Full name <input name=name></label><button>Next</button></form>"
        "<h1>Platform Engineer</h1>"
        '<button onclick="window.pressed = true">Apply</button>'
    )

    async def careers(route: Route) -> None:
        await route.fulfill(content_type="text/html", body=body)

    await page.route("https://careers.acme-robotics.example/**", careers)
    adapter = GenericAdapter(pace=no_pause)
    await adapter.open(page, "https://careers.acme-robotics.example/research/jobs/1")
    assert await page.evaluate("window.pressed") is None
    assert "Full name" in [f.label for f in await adapter.fields(page)]


@pytest.mark.browser
async def test_a_one_box_get_form_posting_to_a_research_path_is_still_read(page: Page) -> None:
    await page.set_content(
        '<form method=get action="/research/apply">'
        "<label>Full name <input name=name></label></form>"
    )
    labels = [f.label for f in await GenericAdapter(pace=no_pause).fields(page)]
    assert "Full name" in labels


@pytest.mark.browser
async def test_a_get_form_to_a_search_path_with_two_text_boxes_is_still_read(page: Page) -> None:
    await page.set_content(
        '<form method=get action="/search"><label>Keyword <input name=q></label>'
        "<label>Location <input name=where></label></form>"
    )
    labels = [f.label for f in await GenericAdapter(pace=no_pause).fields(page)]
    assert {"Keyword", "Location"} <= set(labels)


@pytest.mark.browser
async def test_opening_clicks_an_apply_button_that_opens_a_dialog(page: Page, ats: MockATS) -> None:
    # Radix and shadcn dialog triggers carry aria-haspopup=dialog on their own.
    body = (
        "<h1>Platform Engineer</h1>"
        "<button aria-haspopup=dialog "
        "onclick=\"document.querySelector('[role=dialog]').hidden = false\">Apply</button>"
        f'<div role=dialog hidden><form action="{ats.url("submit/careers")}" method="post">'
        "<label>Name <input name=name></label><button>Submit</button></form></div>"
    )

    async def careers(route: Route) -> None:
        await route.fulfill(content_type="text/html", body=body)

    await page.route("https://careers.acme-robotics.example/**", careers)
    adapter = GenericAdapter(pace=no_pause)
    await adapter.open(page, "https://careers.acme-robotics.example/jobs/1")
    assert [f.label for f in await adapter.fields(page)] == ["Name"]
    assert ats.submissions == []


@pytest.mark.browser
async def test_opening_leaves_a_menu_of_ways_to_apply(page: Page, ats: MockATS) -> None:
    await page.set_content(
        "<h1>Platform Engineer</h1>"
        '<button aria-haspopup=true aria-expanded=false class="dropdown-toggle">Apply</button>'
        '<ul hidden><li><a href="https://www.linkedin.com/jobs">Apply with LinkedIn</a></li></ul>'
    )
    await GenericAdapter(pace=no_pause)._follow_apply(page)
    assert await page.locator("[data-teky-apply]").count() == 0
    assert await page.locator("[aria-expanded=false]").count() == 1


@pytest.mark.browser
async def test_opening_closes_a_welcome_notice_laid_over_the_apply_link(
    page: Page, ats: MockATS
) -> None:
    # Lockheed Martin's Eightfold site greets every visit with one, over the whole page.
    notice = (
        '<div role="dialog" aria-modal="true" id="welcome" style="position:fixed;inset:0;'
        'background:#fff8">Welcome to our new careers site!'
        '<button class=modalClose onclick="this.parentNode.remove()">\u00d7</button></div>'
    )

    async def careers(route: Route) -> None:
        await route.fulfill(
            content_type="text/html; charset=utf-8",
            body=f'<h1>Platform Engineer</h1><a href="{ats.url("ashby")}">Apply</a>{notice}',
        )

    await page.route("https://careers.acme-robotics.example/**", careers)
    await GenericAdapter(pace=no_pause).open(page, "https://careers.acme-robotics.example/jobs/1")
    assert page.url == ats.url("ashby")


@pytest.mark.browser
async def test_a_dialog_asking_for_something_is_left_open(page: Page) -> None:
    await page.set_content(
        '<div role="dialog" aria-modal="true">Do you agree to the privacy terms?'
        "<label><input type=checkbox> I agree</label>"
        '<button onclick="this.parentNode.remove()">Close</button></div>'
    )
    await GenericAdapter(pace=no_pause)._close_notices(page)
    assert await page.get_by_role("dialog").is_visible()


@pytest.mark.browser
async def test_a_notice_closed_only_by_its_label_is_closed(page: Page) -> None:
    await page.set_content(
        '<div role="dialog" aria-modal="true">New look, same jobs!'
        '<button aria-label="Close dialog" onclick="this.parentNode.remove()">'
        "<svg width=10 height=10></svg></button></div>"
    )
    await GenericAdapter(pace=no_pause)._close_notices(page)
    assert await page.get_by_role("dialog").count() == 0


@pytest.mark.browser
async def test_a_notice_is_never_closed_by_accepting_or_submitting(
    page: Page, ats: MockATS
) -> None:
    # A close-ish class on "Accept all", and a bare "close" that would send a form.
    await page.set_content(
        '<div role="dialog" aria-modal="true" id="cookies">We use cookies.'
        "<button class=btn-accept-close onclick=\"document.title = 'accepted'\">Accept all"
        "</button></div>"
        '<div role="dialog" aria-modal="true" id="survey">Rate us'
        f'<form method="post" action="{ats.url("submit/careers")}">'
        '<button class="close">\u00d7</button></form></div>'
    )
    await GenericAdapter(pace=no_pause)._close_notices(page)
    assert await page.title() != "accepted"
    assert await page.locator("#cookies").is_visible()
    assert await page.locator("#survey").is_visible()
    assert ats.submissions == []


@pytest.mark.browser
async def test_a_thank_you_page_with_a_signup_still_reads_as_confirmed(page: Page) -> None:
    await page.set_content(
        "<h1>Thank you for applying!</h1><p>Join our talent community:</p>"
        "<form><input name=first><input name=last><input type=email name=email></form>"
    )
    signals = await read_signals(page)
    assert signals.confirmation
    assert not signals.login_wall


@pytest.mark.browser
async def test_opening_clicks_apply_buttons_repeated_at_the_top_and_bottom(
    page: Page, ats: MockATS
) -> None:
    # Recruitee's postings: the same Apply button in the header and after the description.
    reveal = "<button onclick=\"document.querySelector('form').hidden = false\">Apply</button>"
    await page.set_content(
        f"<h1>Platform Engineer</h1>{reveal}<p>About the role</p>{reveal}"
        f'<form hidden action="{ats.url("submit/careers")}" method="post">'
        "<label>Name <input name=name></label><button>Submit</button></form>"
    )
    await GenericAdapter(pace=no_pause)._follow_apply(page)
    assert await page.locator("input[name=name]").is_visible()
    assert ats.submissions == []


@pytest.mark.browser
async def test_yes_no_buttons_that_would_submit_are_left_to_a_person(
    page: Page, ats: MockATS, documents: Documents
) -> None:
    await page.set_content(
        f'<form action="{ats.url("submit/careers")}" method="post">'
        "<div><label>Are you authorized to work in the US?</label>"
        "<div><button>Yes</button><button>No</button></div></div>"
        "<label>Name <input name=name></label></form>"
    )
    adapter = GenericAdapter(pace=no_pause)
    fields = await adapter.fields(page)
    [group] = [f for f in fields if f.kind == "radio"]

    report = await adapter.fill(page, [answer(group.key, "Yes")], documents, fields=fields)

    assert not report.ok
    assert ats.submissions == []


@pytest.mark.browser
async def test_boxes_are_found_by_their_own_selector_not_their_position(
    page: Page, documents: Documents
) -> None:
    await page.set_content(
        "<form><fieldset><legend>Which offices?</legend>"
        '<input type=checkbox name=office value="">'
        "<label><input type=checkbox name=office value=ny> New York</label>"
        "<label><input type=checkbox name=office value=ny2> New York</label>"
        "<label><input type=checkbox name=office value=bos> Boston</label>"
        "</fieldset></form>"
    )
    adapter = GenericAdapter(pace=no_pause)
    fields = await adapter.fields(page)
    [offices] = fields
    assert offices.options == ["New York", "Boston"]

    report = await adapter.fill(page, [answer(offices.key, ["Boston"])], documents, fields=fields)

    assert report.ok, report.mismatches
    checked = await page.locator("input:checked").evaluate_all("els => els.map(e => e.value)")
    assert checked == ["bos"]


@pytest.mark.browser
async def test_an_exact_fill_takes_no_near_match(
    page: Page, ats: MockATS, documents: Documents
) -> None:
    adapter = GreenhouseAdapter(pace=no_pause)
    await adapter.open(page, ats.url("greenhouse"))
    fields = await adapter.fields(page)

    loose = await adapter.fill(page, [answer("#gender", "female")], documents, fields=fields)
    exact = await adapter.fill(
        page, [answer("#question_32541504", "no")], documents, fields=fields, exact=True
    )

    assert loose.ok
    [miss] = exact.fields
    assert not miss.ok
    assert miss.error == "the reviewed answer isn't among the options any more"


@pytest.mark.browser
async def test_a_board_that_thanks_in_place_is_confirmed(page: Page, ats: MockATS) -> None:
    adapter = GenericAdapter(pace=no_pause, submit_timeout_s=5)
    await adapter.open(page, ats.url("fetch_submit"))
    await page.fill("#name", "Jordan Rivera")

    result = await adapter.submit(page)

    assert result.confirmed
    assert result.url == ats.url("fetch_submit")
    assert result.confirmation_text == "Thanks for applying to Acme Robotics!"
    assert ats.last("fetch").value("name") == "Jordan Rivera"


# Greenhouse's newer board, once filled: the phone country picker shows a flag and the dialing
# code, the upload swaps its input for the file's name, and a multi-select chip wraps its label.
GREENHOUSE_FILLED = """
<form id="application-form">
  <label id="country-label" for="country">Country</label>
  <div class="select__control"><div class="select__single-value">
    <div class="iti__flag iti__us"></div><span>+1</span></div>
    <input id="country" role="combobox" aria-labelledby="country-label" value=""></div>
  <button class="iti__selected-country" aria-label="Change country, selected United States (+1)">
  </button>
  <div role="group" aria-labelledby="upload-label-resume" class="file-upload">
    <div id="upload-label-resume">Resume/CV</div>
    <div class="file-upload__filename"><p>Jordan Rivera Resume.pdf</p></div>
  </div>
  <label id="race-label" for="race">How do you identify?</label>
  <div class="select__control"><div class="select__multi-value css-1-multiValue">
    <div class="select__multi-value__label">White</div></div>
    <input id="race" role="combobox" aria-labelledby="race-label" value=""></div>
</form>
"""


@pytest.mark.browser
async def test_greenhouse_reads_back_its_newer_widgets(page: Page) -> None:
    await page.set_content(GREENHOUSE_FILLED)
    adapter = GreenhouseAdapter(pace=no_pause)
    country = FormField(key="#country", label="Country", kind="combobox", options=[])
    resume = FormField(key="#resume", label="Resume/CV", kind="file")

    assert await adapter._read_back(page, country, "+1") == "United States +1"
    assert await adapter._read_back(page, resume, None) == "Jordan Rivera Resume.pdf"
    assert await adapter.upload_shown(page, resume, "Jordan Rivera Resume.pdf")
    assert not await adapter.upload_shown(page, resume, "Other.pdf")

    current = {f.label: f.current_value for f in await extract_fields(page, probe=False)}
    # The chip and its label both look like a value; it's still one choice.
    assert current["How do you identify?"] == ["White"]


@pytest.mark.browser
@pytest.mark.parametrize(
    ("listed", "read"),
    [
        (
            '<div data-automation-id="file-upload-item">'
            '<span data-automation-id="file-upload-item-name">Jordan Rivera Resume.pdf</span>'
            " Successfully Uploaded</div>",
            "Jordan Rivera Resume.pdf",
        ),
        # An older list with no name element of its own.
        (
            '<div data-automation-id="file-upload-successful">Jordan Rivera Resume.pdf</div>',
            "Jordan Rivera Resume.pdf",
        ),
        ('<div data-automation-id="file-upload-item-name"> </div>', None),
        ("", None),
    ],
)
async def test_workday_reads_an_upload_back_from_its_list(
    page: Page, listed: str, read: str | None
) -> None:
    await page.set_content(f'<input type="file" id="resume">{listed}')
    resume = FormField(key="#resume", label="Resume/CV", kind="file")

    assert await WorkdayAdapter(pace=no_pause)._read_back(page, resume, None) == read


def test_same_value_takes_a_phone_shown_with_its_us_country_code() -> None:
    phone = FormField(key="#phone", label="Phone number", kind="tel")
    assert same_value(phone, "(555) 014-2290", "+15550142290")
    assert same_value(phone, "+1 555 014 2290", "(555) 014-2290")
    assert not same_value(phone, "(555) 014-2290", "+445550142290")
    assert not same_value(phone, "(555) 014-2290", "+1555014229")
    assert not same_value(phone, "(555) 014-2290", "+15550142291")


def test_one_choice_in_a_multi_select_matches_its_answer() -> None:
    race = FormField(key="#race", label="How do you identify?", kind="combobox", options=[])
    assert same_value(race, "White", ["White"])
    assert not same_value(race, "White", ["White", "Asian"])
    assert not same_value(race, "White", [])


@pytest.mark.parametrize(
    ("expected", "shown"),
    [
        ("May 19, 2027", "05/19/2027"),
        ("May 19, 2027", "5/19/2027"),
        ("19 May 2027", "05/19/2027"),
        ("May 19 2027", "2027-05-19"),
        ("2027-05-19", "May 19, 2027"),
        ("05/19/2027", "19 May 2027"),
    ],
)
def test_a_date_box_that_reformats_the_date_still_matches(expected: str, shown: str) -> None:
    start = FormField(key="#s", label="When can you start a new role?", kind="text")
    assert same_value(start, expected, shown)


@pytest.mark.parametrize(
    ("expected", "shown"),
    [
        ("May 19, 2027", "05/20/2027"),
        ("May 19, 2027", "05/19/2028"),
        ("May 19, 2027", "06/19/2027"),
        ("May 2027", "05/19/2027"),
        ("May 19, 2027", "05/2027"),
        ("05/2027", "May 2027"),
        ("May 19, 2027", "19/05/2027"),
        ("5/6/2027", "05/06/2027"),
        ("05/06/2027", "06/05/2027"),
        ("May 19, 2027", "soon"),
        ("May 32, 2027", "05/32/2027"),
        ("ASAP", "asap"),
    ],
)
def test_a_different_or_partial_date_does_not_match(expected: str, shown: str) -> None:
    start = FormField(key="#s", label="When can you start a new role?", kind="text")
    assert not same_value(start, expected, shown)


# Greenhouse's emailed-code step: the first submit asks for 8 characters, one box each, and the
# resubmit with the right code goes through.
EMAIL_CODE_FORM = """
<form id="application-form" onsubmit="event.preventDefault(); step(this)">
  <input name="first_name" value="Jordan">
  <div id="verify"></div>
  <button type="submit">Submit application</button>
</form>
<script>
  function step(form) {
    const boxes = [...document.querySelectorAll("input[id^=security-input-]")];
    if (!boxes.length) {
      document.getElementById("verify").innerHTML =
        "<p>A verification code was sent to you. Enter the 8-character code.</p>" +
        [...Array(8).keys()].map((i) => `<input id="security-input-${i}" maxlength="1">`).join("");
      return;
    }
    if (boxes.map((b) => b.value).join("") === "gukTkqh1") {
      document.body.innerHTML = "<h1>Thank you for applying!</h1>";
    }
  }
</script>
"""


@pytest.mark.browser
async def test_greenhouse_types_the_emailed_code_and_resubmits(page: Page) -> None:
    await page.set_content(EMAIL_CODE_FORM)
    adapter = GreenhouseAdapter(pace=no_pause, submit_timeout_s=2)

    first = await adapter.submit(page)
    assert (first.confirmed, first.blocker) == (False, CODE_REQUESTED)
    assert await adapter.code_requested(page)

    await adapter.enter_code(page, "gukTkqh1")
    second = await adapter.submit(page, after_code=True)
    assert second.confirmed


@pytest.mark.browser
async def test_a_wrong_code_leaves_the_code_step_up(page: Page) -> None:
    await page.set_content(EMAIL_CODE_FORM)
    adapter = GreenhouseAdapter(pace=no_pause, submit_timeout_s=1)
    await adapter.submit(page)

    await adapter.enter_code(page, "WRONGxx1")
    result = await adapter.submit(page, after_code=True)
    assert (result.confirmed, result.blocker) == (False, CODE_REQUESTED)


@pytest.mark.browser
async def test_a_dropdown_that_would_submit_its_form_is_not_picked_from(page: Page) -> None:
    await page.set_content(
        """<form onsubmit="window.sent = true; return false">
          <label for=a>Country</label><button id=a aria-haspopup=listbox>Select One</button>
        </form>"""
    )
    field = FormField(key="#a", label="Country", kind="combobox", options=["Canada"])
    report = await GenericAdapter(pace=no_pause).fill(
        page,
        [Answer(field_key="#a", value="Canada", source="profile", confidence=1)],
        Documents(),
        fields=[field],
    )

    assert not report.ok
    assert await page.evaluate("() => !!window.sent") is False


@pytest.mark.browser
async def test_a_radio_hidden_behind_its_label_is_picked_through_the_label(page: Page) -> None:
    # Recruitee clips the real radios to nothing and draws a label in their place.
    hidden = "position:absolute;width:1px;height:1px;clip:rect(0,0,0,0);overflow:hidden"
    await page.set_content(
        "<p>Will you require sponsorship?</p>"
        + "".join(
            f'<div style="position:relative"><input type=radio name=sponsor id=s{i} '
            f'value={v} style="{hidden}"><label for=s{i}><span></span>{v}</label></div>'
            for i, v in enumerate(["Yes", "No"])
        )
    )
    [field] = [f for f in await extract_fields(page) if f.kind == "radio"]
    report = await GenericAdapter(pace=no_pause).fill(
        page, [answer(field.key, "No")], Documents(), fields=[field]
    )

    assert report.ok, report.fields
    assert await page.locator("#s1").is_checked()


@pytest.mark.browser
async def test_a_phone_box_that_starts_at_the_dialing_code_keeps_it(page: Page) -> None:
    # The box reads anything after "+" as one international number, so clearing the code turns
    # "(540) 555-0187" into "+5405550187".
    await page.set_content(
        "<label for=p>Phone number</label><input type=tel id=p value=+1 "
        "oninput=\"this.value = '+' + this.value.replace(/\\D/g, '')\">"
    )
    field = FormField(key="#p", label="Phone number", kind="tel", current_value="+1")
    report = await GenericAdapter(pace=no_pause).fill(
        page, [answer("#p", "(540) 555-0187")], Documents(), fields=[field]
    )

    assert report.ok, report.fields
    assert await page.locator("#p").input_value() == "+15405550187"


@pytest.mark.browser
async def test_a_date_box_that_reformats_what_is_typed_is_not_a_mismatch(page: Page) -> None:
    await page.set_content(
        "<label for=d>When can you start a new role?</label><input type=text id=d "
        'oninput="const m = this.value.match(/^May (\\d+), (\\d+)$/); '
        "if (m) this.value = '05/' + m[1].padStart(2, '0') + '/' + m[2]\">"
    )
    field = FormField(key="#d", label="When can you start a new role?", kind="text")
    report = await GenericAdapter(pace=no_pause).fill(
        page, [answer("#d", "May 19, 2027")], Documents(), fields=[field]
    )

    assert report.ok, report.fields
    assert await page.locator("#d").input_value() == "05/19/2027"


@pytest.mark.browser
async def test_generic_open_waits_for_a_form_drawn_by_script(page: Page, ats: MockATS) -> None:
    # Fetched and drawn after the page has loaded, the way many careers sites do it.
    body = (
        "<form role=search><input type=search name=q aria-label=Search></form>"
        "<h1>Platform Engineer</h1><div id=app>Loading</div><script>setTimeout(() => {"
        "document.getElementById('app').innerHTML = '<form><label>Full name "
        "<input name=name></label><label>Email <input type=email name=email></label></form>'"
        "}, 1500)</script>"
    )

    async def careers(route: Route) -> None:
        await route.fulfill(content_type="text/html", body=body)

    await page.route("https://careers.acme-robotics.example/**", careers)
    adapter = GenericAdapter(pace=no_pause)
    await adapter.open(page, "https://careers.acme-robotics.example/jobs/1")

    assert [f.label for f in await adapter.fields(page)][-2:] == ["Full name", "Email"]


async def test_a_menu_answer_already_chosen_is_left_as_it_is() -> None:
    # CVS kept an earlier run's pick, its pill over the menu, so its choices couldn't be read.
    path = "Job Boards > Internet - Job Boards/Search Engines"
    field = FormField(key="#source--source", label="How Did You Hear About Us?", kind="combobox")
    shown = ["Internet - Job Boards/Search Engines"]
    # Nothing on the page is touched, so there's no page to give it.
    picked = await GenericAdapter()._search_and_pick(cast(Page, None), field, path, shown)
    assert picked == shown[0]
    assert same_value(field, path, shown)


async def test_a_menu_row_labelled_with_spaces_around_it_is_found(page: Page) -> None:
    # Booz Allen's top-level "Job Board " has a trailing space in its label.
    await page.set_content(
        "<div id=menu role=listbox>"
        '<div role=option aria-label="Job Board  not checked">'
        '<div data-automation-label="Job Board ">Job Board </div></div>'
        '<div role=option aria-label="Job Boards not checked">'
        '<div data-automation-label="Job Boards">Job Boards</div></div></div>'
    )
    menu = page.locator("#menu")
    board = await scrolled_to(menu, "Job Board")
    boards = await scrolled_to(menu, "Job Boards")
    assert (await board.inner_text()).strip() == "Job Board"
    assert (await boards.inner_text()).strip() == "Job Boards"


def virtual_menu(lists: dict[str, list[str]], delay_ms: int = 0) -> str:
    """A list drawn four rows at a time, the way Workday draws a long one; a choice named in
    `lists` by its path opens that list, drawn `delay_ms` after the click."""
    return VIRTUAL_MENU_JS.replace("LISTS", json.dumps(lists)).replace("DELAY", str(delay_ms))


VIRTUAL_MENU_JS = """<div id=menu role=listbox
style="height:100px;overflow-y:auto;position:relative"><div id=spacer></div></div><script>
const menu = document.getElementById("menu");
const lists = LISTS;
let items = lists.top;
let path = "";
const at = (o) => (path ? `${path} > ${o}` : o);
const draw = () => {
  menu.querySelectorAll("[role=option]").forEach((row) => row.remove());
  document.getElementById("spacer").style.height = `${items.length * 25}px`;
  const first = Math.floor(menu.scrollTop / 25);
  items.slice(first, first + 4).forEach((o, i) => {
    const row = document.createElement("div");
    row.setAttribute("role", "option");
    row.setAttribute("aria-label", `${o} not checked`);
    row.style.cssText = `position:absolute;top:${(first + i) * 25}px;height:25px`;
    row.innerHTML = `<div data-automation-label="${o}">${o}</div>` +
      (lists[at(o)] ? '<span class="wd-icon-chevron-right-small"></span>' : "");
    row.addEventListener("click", () => {
      const key = at(o);
      if (!lists[key]) menu.dataset.picked = o;
      else setTimeout(() => { path = key; items = lists[key]; menu.scrollTop = 0; draw(); }, DELAY);
    });
    menu.append(row);
  });
};
menu.addEventListener("scroll", draw);
draw();
</script>"""
BOARDS = ["Indeed", "A1", "A2", "A3", "A4", "A5", "A6", "A7"]
VIRTUAL_MENU = virtual_menu({"top": ["Advertising", "Job Boards"], "Job Boards": BOARDS})


async def test_a_fallback_at_the_top_of_a_list_drawn_in_part_is_found(page: Page) -> None:
    await page.set_content(VIRTUAL_MENU)
    adapter = GenericAdapter()
    adapter.settle_ms = 300
    menu = page.locator("#menu")

    taken = await adapter._walk(menu, "Job Boards > ClearanceJobs", ["LinkedIn", "Indeed"])

    assert taken == "Job Boards > Indeed"
    assert await menu.get_attribute("data-picked") == "Indeed"


async def test_a_missing_step_with_nothing_to_fall_back_on_is_named(page: Page) -> None:
    await page.set_content(VIRTUAL_MENU)
    adapter = GenericAdapter()
    adapter.settle_ms = 300
    started = asyncio.get_running_loop().time()

    with pytest.raises(FillError, match="'ClearanceJobs' isn't under 'Job Boards'"):
        await adapter._walk(page.locator("#menu"), "Job Boards > ClearanceJobs")
    assert asyncio.get_running_loop().time() - started < 10


async def test_a_last_step_that_opens_more_takes_one_of_the_fallbacks(page: Page) -> None:
    await page.set_content(VIRTUAL_MENU)
    adapter = GenericAdapter()
    adapter.settle_ms = 300
    menu = page.locator("#menu")

    taken = await adapter._walk(menu, "Job Boards", ["LinkedIn", "Indeed"])

    assert taken == "Job Boards > Indeed"
    assert await menu.get_attribute("data-picked") == "Indeed"


async def test_a_last_step_that_opens_more_is_named_where_nothing_falls_back(page: Page) -> None:
    await page.set_content(VIRTUAL_MENU)
    adapter = GenericAdapter()
    adapter.settle_ms = 300

    with pytest.raises(
        FillError, match="'Job Boards' opens more choices: Indeed, A1, A2, A3, A4, A5, A6, A7;"
    ):
        await adapter._walk(page.locator("#menu"), "Job Boards")


async def test_a_sub_list_of_only_other_rows_takes_the_other_one(page: Page) -> None:
    # PwC's Social Media lists "Other social media channel" and no LinkedIn.
    await page.set_content(
        virtual_menu(
            {
                "top": ["Advertising", "Job Boards"],
                "Job Boards": ["Facebook", "Tik Tok", "Other social media channel"],
            }
        )
    )
    adapter = GenericAdapter()
    adapter.settle_ms = 300
    menu = page.locator("#menu")

    taken = await adapter._walk(menu, "Job Boards", ["LinkedIn", "Indeed"])

    assert taken == "Job Boards > Other social media channel"
    assert await menu.get_attribute("data-picked") == "Other social media channel"


async def test_a_sub_list_of_one_row_under_the_company_site_takes_it(page: Page) -> None:
    # Elevance's "Careers Page" opens a list of only "Careers at Elevance Health".
    await page.set_content(
        virtual_menu(
            {
                "top": ["Career Fair", "Careers Page", "Other"],
                "Careers Page": ["Careers at Acme Robotics"],
            }
        )
    )
    adapter = GenericAdapter()
    adapter.settle_ms = 300
    menu = page.locator("#menu")

    taken = await adapter._walk(menu, "Careers Page", FALLBACK_SOURCES)

    assert taken == "Careers Page > Careers at Acme Robotics"
    assert await menu.get_attribute("data-picked") == "Careers at Acme Robotics"


@pytest.mark.parametrize(
    ("tier", "only_row"),
    [
        ("Social Media", "Facebook"),
        ("Job Board", "Dice"),
        ("University/College", "Acme State University"),
    ],
)
async def test_a_lone_row_under_another_tier_still_stops(
    page: Page, tier: str, only_row: str
) -> None:
    await page.set_content(
        virtual_menu({"top": ["Career Fair", tier, "Careers Page"], tier: [only_row]})
    )
    adapter = GenericAdapter()
    adapter.settle_ms = 300

    with pytest.raises(FillError, match="opens more choices"):
        await adapter._walk(page.locator("#menu"), tier, FALLBACK_SOURCES)


async def test_a_step_below_the_rows_first_drawn_is_still_clicked(page: Page) -> None:
    # Maxar's "Social Media" is last of six, out of view until the list is scrolled.
    top = ["Advertising", "B1", "B2", "B3", "B4", "B5", "Job Boards"]
    await page.set_content(virtual_menu({"top": top, "Job Boards": BOARDS}))
    adapter = GenericAdapter()
    adapter.settle_ms = 300
    menu = page.locator("#menu")

    taken = await adapter._walk(menu, "Job Boards", ["LinkedIn", "Indeed"])

    assert taken == "Job Boards > Indeed"
    assert await menu.get_attribute("data-picked") == "Indeed"


async def test_a_step_named_like_the_one_above_waits_for_its_own_list(page: Page) -> None:
    # Nasdaq's "LinkedIn > LinkedIn", with the second list drawn a moment after the click.
    lists = {"top": ["Advertising", "LinkedIn"], "LinkedIn": ["Facebook", "LinkedIn"]}
    await page.set_content(virtual_menu(lists, delay_ms=250))
    adapter = GenericAdapter()
    adapter.settle_ms = 1000
    menu = page.locator("#menu")

    taken = await adapter._walk(menu, "LinkedIn > LinkedIn")

    assert taken == "LinkedIn > LinkedIn"
    assert await menu.get_attribute("data-picked") == "LinkedIn"


async def test_a_list_drawn_late_under_a_last_step_takes_a_fallback(page: Page) -> None:
    lists = {"top": ["Advertising", "Job Boards"], "Job Boards": BOARDS}
    await page.set_content(virtual_menu(lists, delay_ms=250))
    adapter = GenericAdapter()
    adapter.settle_ms = 1000
    menu = page.locator("#menu")

    taken = await adapter._walk(menu, "Job Boards", ["LinkedIn", "Indeed"])

    assert taken == "Job Boards > Indeed"
    assert await menu.get_attribute("data-picked") == "Indeed"


async def test_a_fallback_that_opens_more_goes_on_down(page: Page) -> None:
    lists = {
        "top": ["Advertising", "Job Boards"],
        "Job Boards": ["A1", "Indeed"],
        "Job Boards > Indeed": ["Indeed Apply", "Other"],
    }
    await page.set_content(virtual_menu(lists))
    adapter = GenericAdapter()
    adapter.settle_ms = 300
    menu = page.locator("#menu")

    taken = await adapter._walk(menu, "Job Boards", ["LinkedIn", "Indeed"])

    assert taken == "Job Boards > Indeed > Other"
    assert await menu.get_attribute("data-picked") == "Other"


async def test_fallbacks_that_still_open_more_lists_are_named(page: Page) -> None:
    lists = {
        "top": ["Job Boards"],
        "Job Boards": ["Indeed"],
        "Job Boards > Indeed": ["Indeed"],
        "Job Boards > Indeed > Indeed": ["Indeed"],
        "Job Boards > Indeed > Indeed > Indeed": ["Indeed"],
    }
    await page.set_content(virtual_menu(lists))
    adapter = GenericAdapter()
    adapter.settle_ms = 300

    with pytest.raises(FillError, match="'Indeed' opens more choices"):
        await adapter._walk(page.locator("#menu"), "Job Boards", ["Indeed"])


# Compassion's Workday questionnaire, trimmed: its checkboxes carry no name, so only the
# fieldset holds them together, under a legend one fieldset further out.
WORKDAY_CHECKBOX_GROUP = """
<div data-automation-id="formField-efd98b124a801001fb871542cc8a0004"><fieldset>
  <legend><div id="checkbox-group-label11"><div data-automation-id="richText"><p>
    <b>Type of employment desired</b><abbr title="required">*</abbr></p></div></div></legend>
  <div><div><span data-automation-id="744584313-rows_3">
    <fieldset data-automation-id="efd98b124a801001fb871542cc8a0004-CheckboxGroup"
      id="primaryQuestionnaire--efd98b124a801001fb871542cc8a0004" aria-required="true">
      <div><div aria-label="grid" role="grid" tabindex="0"><div role="row">
        <div role="row"><div role="cell"><div><div>
          <input id="c48d2fb4e0401001eaf1cc0e6b660001-efd98b124a801001fb871542cc8a0004"
            type="checkbox" aria-checked="false" aria-required="true"></div>
          <label for="c48d2fb4e0401001eaf1cc0e6b660001-efd98b124a801001fb871542cc8a0004"
            >Full-time</label></div></div></div>
        <div role="row"><div role="cell"><div><div>
          <input id="c48d2fb4e0401001eaf1cca8253a0000-efd98b124a801001fb871542cc8a0004"
            type="checkbox" aria-checked="false" aria-required="true"></div>
          <label for="c48d2fb4e0401001eaf1cca8253a0000-efd98b124a801001fb871542cc8a0004"
            >Part-time</label></div></div></div>
        <div role="row"><div role="cell"><div><div>
          <input id="c48d2fb4e0401001eaf1cca8253a0001-efd98b124a801001fb871542cc8a0004"
            type="checkbox" aria-checked="false" aria-required="true"></div>
          <label for="c48d2fb4e0401001eaf1cca8253a0001-efd98b124a801001fb871542cc8a0004"
            >Temporary</label></div></div></div>
      </div></div></div>
    </fieldset></span></div></div>
</fieldset></div>
<div data-automation-id="formField-agree"><input id="agree" type="checkbox">
  <label for="agree">I agree to the terms</label></div>
"""


@pytest.mark.browser
async def test_unnamed_checkboxes_in_one_fieldset_are_one_question(page: Page) -> None:
    await page.set_content(WORKDAY_CHECKBOX_GROUP)
    adapter = GenericAdapter(pace=no_pause)
    group, agree = await adapter.fields(page)

    assert (group.label, group.kind, group.required) == (
        "Type of employment desired",
        "checkbox",
        True,
    )
    assert group.options == ["Full-time", "Part-time", "Temporary"]
    assert group.current_value == []
    # A lone box beside the group is still its own question.
    assert (agree.label, agree.options) == ("I agree to the terms", ["I agree to the terms"])

    report = await adapter.fill(page, [answer(group.key, ["Temporary"])], Documents())
    assert report.ok, report.mismatches
    ticked = page.locator("input[type=checkbox]:checked")
    assert await ticked.evaluate_all("boxes => boxes.map(b => b.id)") == [
        "c48d2fb4e0401001eaf1cca8253a0001-efd98b124a801001fb871542cc8a0004"
    ]


@pytest.mark.browser
@pytest.mark.parametrize(
    "html",
    [
        # No question over them: two lone boxes that happen to share a fieldset.
        "<fieldset><div><input type=checkbox id=a><label for=a>I agree to the privacy policy"
        "</label></div><div><input type=checkbox id=b><label for=b>Send me job alerts by SMS"
        "</label></div></fieldset>",
        # Two alike: each "Yes" answers its own question.
        "<fieldset><legend>Consent</legend><div><input type=checkbox id=a>"
        "<label for=a>Yes</label></div><div><input type=checkbox id=b>"
        "<label for=b>Yes</label></div></fieldset>",
        # A dropdown beside them: the legend may be its question, not theirs.
        "<fieldset><legend>Preferences</legend><button type=button aria-haspopup=listbox>"
        "Select One</button><div><input type=checkbox id=a><label for=a>Remote</label></div>"
        "<div><input type=checkbox id=b><label for=b>Relocate</label></div></fieldset>",
    ],
)
async def test_unnamed_checkboxes_are_not_grouped_without_a_clear_question(
    page: Page, html: str
) -> None:
    await page.set_content(html)
    fields = await GenericAdapter(pace=no_pause).fields(page)
    assert [len(f.options) for f in fields if f.kind == "checkbox"] == [1, 1]


@pytest.mark.browser
@pytest.mark.parametrize(
    ("html", "counts"),
    [
        # No question over them: two consents that happen to share a fieldset.
        (
            "<fieldset><div><input type=checkbox id=a name=privacy><label for=a>I agree to the "
            "privacy policy</label></div><div><input type=checkbox id=b name=sms><label for=b>"
            "Send me job alerts by SMS</label></div></fieldset>",
            [1, 1],
        ),
        # Each caption is label-like, but it names its own box, not a question over both.
        (
            "<fieldset><label class=checkbox><input type=checkbox name=privacy>"
            "<span class='checkbox-label'>I agree to the privacy policy</span></label>"
            "<label class=checkbox><input type=checkbox name=sms>"
            "<span class='checkbox-label'>Send me job alerts by SMS</span></label></fieldset>",
            [1, 1],
        ),
        # Two boxes sharing a name are a group by name, not by the fieldset.
        (
            "<fieldset><div><input type=checkbox id=a name=x><label for=a>Remote</label></div>"
            "<div><input type=checkbox id=b name=x><label for=b>Hybrid</label></div></fieldset>",
            [2],
        ),
    ],
)
async def test_named_boxes_without_a_heading_stay_separate(
    page: Page, html: str, counts: list[int]
) -> None:
    await page.set_content(html)
    fields = await GenericAdapter(pace=no_pause).fields(page)
    assert [len(f.options) for f in fields if f.kind == "checkbox"] == counts


@pytest.mark.browser
async def test_named_boxes_under_a_legend_are_one_question(page: Page) -> None:
    await page.set_content(
        "<fieldset><legend>Consent</legend><div><input type=checkbox id=a name=privacy required>"
        "<label for=a>I agree to the privacy policy</label></div><div><input type=checkbox id=b "
        "name=sms><label for=b>Send me job alerts by SMS</label></div></fieldset>"
    )
    [consent] = await GenericAdapter(pace=no_pause).fields(page)
    assert (consent.label, consent.kind, consent.required) == ("Consent", "checkbox", True)
    assert consent.options == ["I agree to the privacy policy", "Send me job alerts by SMS"]


def ashby_checkbox_group(path: str, question: str, options: list[str]) -> str:
    boxes = "".join(
        f"<div><span><input type=checkbox id={path}-{i} name='{o}'></span>"
        f"<label for={path}-{i}>{o}</label></div>"
        for i, o in enumerate(options)
    )
    return (
        f"<div data-field-path={path}><fieldset><label class=question-title for={path}>"
        f"{question}</label>{boxes}</fieldset></div>"
    )


@pytest.mark.browser
async def test_checkbox_groups_sharing_an_option_label_stay_apart(page: Page) -> None:
    await page.set_content(
        ashby_checkbox_group("q1", "Clearance?", ["None", "Other", "Secret"])
        + ashby_checkbox_group("q2", "Cloud?", ["Other", "None", "AWS"])
    )
    fields = await GenericAdapter(pace=no_pause).fields(page)
    assert [(f.label, f.options) for f in fields] == [
        ("Clearance?", ["None", "Other", "Secret"]),
        ("Cloud?", ["Other", "None", "AWS"]),
    ]
    for field in fields:
        assert await page.locator(field.key).count() == 3


LONE_NONE = (
    "<div><input type=checkbox id=lone name=None required>"
    "<label for=lone>None of the above apply to me</label></div>"
)


async def assert_group_and_lone_box_apart(page: Page) -> None:
    fields = await GenericAdapter(pace=no_pause).fields(page)
    by_label = {f.label: f for f in fields}
    assert set(by_label) == {"Clearance?", "None of the above apply to me"}
    group, lone = by_label["Clearance?"], by_label["None of the above apply to me"]
    assert group.options == ["None", "Secret", "Top Secret"]
    assert lone.options == ["None of the above apply to me"]
    assert await page.locator(group.key).count() == 3
    assert await page.locator(lone.key).count() == 1


@pytest.mark.browser
async def test_lone_checkbox_sharing_a_grouped_box_name_stays_its_own_question(
    page: Page,
) -> None:
    group = ashby_checkbox_group("q1", "Clearance?", ["None", "Secret", "Top Secret"])
    await page.set_content(group + LONE_NONE)
    await assert_group_and_lone_box_apart(page)


@pytest.mark.browser
async def test_lone_checkbox_before_a_group_sharing_its_name_stays_its_own_question(
    page: Page,
) -> None:
    group = ashby_checkbox_group("q1", "Clearance?", ["None", "Secret", "Top Secret"])
    await page.set_content(LONE_NONE + group)
    await assert_group_and_lone_box_apart(page)


@pytest.mark.browser
async def test_a_group_key_never_reaches_boxes_outside_the_group(page: Page) -> None:
    # One data-field-path around a whole section: its boxes are not all this group's.
    await page.set_content(
        "<div data-field-path=section><fieldset><label class=question-title>Clearance?</label>"
        "<div><input type=checkbox id=a name=None><label for=a>None</label></div>"
        "<div><input type=checkbox id=b name=Secret><label for=b>Secret</label></div></fieldset>"
        "<div><input type=checkbox id=c name=terms><label for=c>I agree</label></div></div>"
    )
    fields = await GenericAdapter(pace=no_pause).fields(page)
    (clearance,) = [f for f in fields if f.label == "Clearance?"]
    assert await page.locator(clearance.key).count() == 2


@pytest.mark.browser
async def test_nested_fieldsets_make_one_group_each_not_overlapping_ones(page: Page) -> None:
    await page.set_content(
        "<fieldset><legend>Where could you work?</legend>"
        "<div><input type=checkbox id=r><label for=r>Remote</label></div>"
        "<fieldset><legend>US offices</legend>"
        "<div><input type=checkbox id=n><label for=n>New York</label></div>"
        "<div><input type=checkbox id=b><label for=b>Boston</label></div></fieldset></fieldset>"
    )
    fields = await GenericAdapter(pace=no_pause).fields(page)
    options = sorted(o for f in fields for o in f.options)
    assert options == ["Boston", "New York", "Remote"]
    assert ("US offices", ["New York", "Boston"]) in [(f.label, f.options) for f in fields]


def named_box(name: str, id_: str, label: str) -> str:
    return f"<div><input type=checkbox name={name} id={id_}><label for={id_}>{label}</label></div>"


@pytest.mark.browser
@pytest.mark.parametrize(
    "html",
    [
        "<fieldset><legend>Skills</legend><fieldset><legend>Front</legend>"
        + named_box("s", "r", "React")
        + named_box("s", "v", "Vue")
        + "</fieldset><fieldset><legend>Back</legend>"
        + named_box("s", "g", "Go")
        + named_box("s", "u", "Rust")
        + "</fieldset></fieldset>",
        "<fieldset><legend>Front</legend>"
        + named_box("s", "r", "React")
        + named_box("s", "v", "Vue")
        + "</fieldset><fieldset><legend>Back</legend>"
        + named_box("s", "g", "Go")
        + named_box("s", "u", "Rust")
        + "</fieldset>",
        # Back's "s" box belongs to the question its fieldset asks, so Front's key must skip it.
        "<fieldset><legend>Front</legend>"
        + named_box("s", "r", "React")
        + named_box("s", "v", "Vue")
        + "</fieldset><fieldset><legend>Back</legend>"
        + named_box("s", "g", "Go")
        + named_box("t", "u", "Rust")
        + "</fieldset>",
    ],
    ids=["nested", "siblings", "one-taken-by-a-group"],
)
async def test_one_checkbox_name_across_fieldsets_loses_no_option(page: Page, html: str) -> None:
    await page.set_content(html)
    fields = await GenericAdapter(pace=no_pause).fields(page)
    assert sorted(o for f in fields for o in f.options) == ["Go", "React", "Rust", "Vue"]
    for field in fields:
        assert await page.locator(field.key).count() == len(field.options)


@pytest.mark.browser
async def test_a_hidden_radio_option_keeps_the_key_off_the_page_loads_uuid(page: Page) -> None:
    load = "c094c385-0000-4000-8000-000000000001"
    question = "092ece57-0000-4000-8000-000000000002"
    radios = "".join(
        f"<input type=radio name={load}_{question} id=o{i}{hidden}><label for=o{i}>{o}</label>"
        for i, (o, hidden) in enumerate([("Yes", ""), ("No", ""), ("Skip", " hidden")])
    )
    await page.set_content(f"<fieldset><legend>Clearance?</legend>{radios}</fieldset>")
    [clearance] = await GenericAdapter(pace=no_pause).fields(page)
    assert clearance.options == ["Yes", "No"]
    assert load not in clearance.key


@pytest.mark.browser
async def test_a_radio_groups_own_label_beats_a_section_legend_further_out(page: Page) -> None:
    await page.set_content(
        "<fieldset><legend>Voluntary Self-Identification</legend><fieldset>"
        "<div role=radiogroup aria-labelledby=q><span id=q>What is your gender?</span>"
        "<input type=radio name=g id=m><label for=m>Male</label>"
        "<input type=radio name=g id=f><label for=f>Female</label></div></fieldset></fieldset>"
    )
    [gender] = await GenericAdapter(pace=no_pause).fields(page)
    assert gender.label == "What is your gender?"


DIGITS_ONLY_JS = (
    "() => document.querySelectorAll('input[data-digits]').forEach(el => {"
    " const set = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set;"
    " el.addEventListener('input', () => set.call(el, el.value.replace(/\\D/g, ''))); })"
)
SALARY_RANGE = "$120,000 - $125,000"


def salary_answer(key: str, *aliases: str) -> Answer:
    return Answer(
        field_key=key,
        value=SALARY_RANGE,
        aliases=list(aliases),
        source="profile",
        confidence=0.95,
    )


async def fill_salary_box(page: Page, box: str, *aliases: str) -> FieldFill:
    adapter = GenericAdapter(pace=no_pause)
    await page.set_content(f"<label for=s>Desired salary</label>{box}")
    await page.evaluate(DIGITS_ONLY_JS)
    fields = await adapter.fields(page)
    report = await adapter.fill(page, [salary_answer("#s", *aliases)], Documents(), fields=fields)
    [filled] = report.fields
    return filled


@pytest.mark.browser
async def test_a_workday_number_only_salary_box_gets_the_single_figure(
    page: Page, ats: MockATS
) -> None:
    await page.goto(ats.capture_pages("workday-salary-number-only")[0])
    await page.evaluate(
        "() => document.querySelectorAll('input[id^=\"primaryQuestionnaire--\"]').forEach(el => {"
        " const set = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set;"
        " el.addEventListener('input', () => set.call(el, el.value.replace(/\\D/g, ''))); })"
    )
    adapter = WorkdayAdapter(pace=no_pause, page_timeout_ms=2_000)
    fields = await adapter.fields(page)
    [salary] = [f for f in fields if f.label.lower().startswith("what is your desired annual")]
    report = await adapter.fill(
        page, [salary_answer(salary.key, "120000")], Documents(), fields=[salary]
    )
    [filled] = report.fields
    assert filled.ok, filled
    assert filled.expected == filled.actual == "120000"


@pytest.mark.browser
async def test_a_workday_personal_mobile_device_type_is_picked(
    page: Page, ats: MockATS, profile: Profile
) -> None:
    await page.goto(ats.capture_pages("workday-phone-device-type-personal")[0])
    adapter = WorkdayAdapter(pace=no_pause, page_timeout_ms=2_000)
    fields = await adapter.fields(page)
    [device] = [f for f in fields if f.label.lower().startswith("phone device type")]
    answer = deterministic_answer(device, profile)
    assert isinstance(answer, Answer), answer
    assert answer.value == "Personal Mobile"
    report = await adapter.fill(page, [answer], Documents(), fields=[device])
    [filled] = report.fields
    assert filled.ok, filled
    assert filled.actual == "Personal Mobile"


@pytest.mark.browser
async def test_a_workday_terms_box_reads_the_text_above_it(page: Page, ats: MockATS) -> None:
    await page.goto(ats.capture_pages("workday-terms-certify-above")[0])
    adapter = WorkdayAdapter(pace=no_pause, page_timeout_ms=2_000)
    fields = await adapter.fields(page)
    [terms] = [f for f in fields if "acceptTermsAndAgreements" in f.key]
    assert terms.help_text is not None
    assert "release all parties" in terms.help_text
    assert terms_box_answer(terms, "Northwind") is None
    [gender] = [f for f in fields if f.label.lower() == "gender"]
    assert gender.help_text is None
    # Another field, or an empty text block, sits between these boxes and the text above.
    [privacy] = [f for f in fields if "acceptPrivacy" in f.key]
    assert privacy.help_text is None
    [alerts] = [f for f in fields if "acceptAlerts" in f.key]
    assert alerts.help_text is None


@pytest.mark.browser
async def test_a_workday_desired_wage_box_gets_the_single_figure(
    page: Page, ats: MockATS, profile: Profile
) -> None:
    await page.goto(ats.capture_pages("workday-desired-wage-whole-number")[0])
    adapter = WorkdayAdapter(pace=no_pause, page_timeout_ms=2_000)
    fields = await adapter.fields(page)
    [wage] = [f for f in fields if f.label.lower().startswith("what is your desired wage")]
    answer = deterministic_answer(wage, profile)
    assert isinstance(answer, Answer), answer
    report = await adapter.fill(page, [answer], Documents(), fields=[wage])
    [filled] = report.fields
    assert filled.ok, filled
    assert filled.expected == filled.actual == "120000"


@pytest.mark.browser
async def test_a_type_number_salary_box_gets_the_single_figure(page: Page) -> None:
    filled = await fill_salary_box(page, "<input id=s type=number>", "120000")
    assert filled.ok, filled
    assert filled.expected == filled.actual == "120000"


@pytest.mark.browser
async def test_an_inputmode_numeric_salary_box_gets_the_single_figure(page: Page) -> None:
    filled = await fill_salary_box(page, "<input id=s inputmode=numeric>", "120000")
    assert filled.ok, filled
    assert filled.expected == filled.actual == "120000"


@pytest.mark.browser
async def test_a_text_salary_box_keeps_the_range(page: Page) -> None:
    filled = await fill_salary_box(page, "<input id=s type=text>", "120000")
    assert filled.ok, filled
    assert filled.expected == filled.actual == SALARY_RANGE


@pytest.mark.browser
async def test_a_digits_stripping_salary_box_with_no_figure_still_mismatches(page: Page) -> None:
    filled = await fill_salary_box(page, "<input id=s data-digits>")
    assert not filled.ok
    assert filled.actual == "120000125000"


@pytest.mark.browser
async def test_a_digits_only_salary_box_already_holding_the_figure_is_left_alone(
    page: Page,
) -> None:
    adapter = GenericAdapter(pace=no_pause)
    await page.set_content(
        "<label for=s>Desired salary</label><input id=s data-digits value=120000>"
    )
    await page.evaluate(DIGITS_ONLY_JS)
    await page.evaluate(
        "() => { window.typed = 0;"
        " document.getElementById('s').addEventListener('input', () => window.typed++); }"
    )
    fields = await adapter.fields(page)
    report = await adapter.fill(page, [salary_answer("#s", "120000")], Documents(), fields=fields)
    [filled] = report.fields
    assert filled.ok, filled
    assert filled.expected == filled.actual == "120000"
    assert await page.evaluate("window.typed") == 0


@pytest.mark.browser
async def test_generic_fill_takes_an_intl_tel_phone_capture(
    page: Page, ats: MockATS, documents: Documents
) -> None:
    await page.goto(ats.capture_pages("clinchtalent-phone-intl-tel")[0])
    adapter = GenericAdapter(pace=no_pause)
    fields = await adapter.fields(page)
    phone_key = next(f.key for f in fields if f.kind == "tel")
    # The phone goes first so focus leaves the box and the page rewrites it with +1.
    report = await adapter.fill(
        page,
        [answer(phone_key, "(555) 014-2290"), answer("#form_first_name_7_0_0", "Jordan")],
        documents,
        fields=fields,
    )
    assert outcome(report)[phone_key] == ("+15550142290", True)
