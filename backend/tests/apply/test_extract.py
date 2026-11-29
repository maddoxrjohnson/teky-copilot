import asyncio

import pytest
from playwright.async_api import FilePayload, Page

from teky.apply.form import FormField, extract_fields
from tests.apply.mock_ats import MockATS

pytestmark = pytest.mark.browser

LEVER_CARD = "cards[8f1e2d3c-0000-4000-8000-00000000c4d5]"


def summary(fields: list[FormField]) -> list[tuple[str, str, bool]]:
    return [(f.label, f.kind, f.required) for f in fields]


def by_label(fields: list[FormField]) -> dict[str, FormField]:
    return {f.label: f for f in fields}


async def test_greenhouse(page: Page, ats: MockATS) -> None:
    await page.goto(ats.url("greenhouse"))
    fields = await extract_fields(page)

    assert summary(fields) == [
        ("First Name", "text", True),
        ("Last Name", "text", True),
        ("Preferred First Name", "text", False),
        ("Email", "email", True),
        ("Country", "combobox", True),
        ("Phone", "tel", True),
        ("Location (City)", "combobox", True),
        ("Resume/CV", "file", True),
        ("Cover Letter", "file", False),
        ("LinkedIn Profile", "text", False),
        ("Website", "text", False),
        ("Are you legally authorized to work in the United States?", "combobox", True),
        (
            "Will you now or in the future require sponsorship for employment visa status "
            "(e.g. H-1B visa status)?",
            "combobox",
            True,
        ),
        ("How did you hear about this job?", "combobox", False),
        ("How many years of professional experience do you have with Kubernetes?", "text", True),
        ("Why do you want to work at Acme Robotics?", "textarea", True),
        ("Which offices could you work from?", "checkbox", True),
        ("Gender", "combobox", False),
        ("Are you Hispanic/Latino?", "combobox", False),
        ("Veteran Status", "combobox", False),
        ("Disability Status", "combobox", False),
    ]
    fields_by = by_label(fields)
    assert fields_by["First Name"].key == "#first_name"
    assert fields_by["First Name"].section == "Apply for this job"
    assert fields_by["Gender"].section == "Voluntary Self-Identification"
    # The react-select menus are only rendered while open, so these come from probing them.
    assert fields_by["Gender"].options == ["Male", "Female", "Decline To Self Identify"]
    assert fields_by["Country"].options[0] == "United States +1"
    # A search-as-you-type location field has nothing to pick until something is typed.
    assert fields_by["Location (City)"].options == []
    assert not fields_by["Location (City)"].is_choice
    offices = fields_by["Which offices could you work from?"]
    assert offices.key == 'input[type=checkbox][name="question_32541508[]"]'
    assert offices.options == ["New York", "Boston", "Remote (US)"]
    assert await page.locator("[role=listbox]:visible").count() == 0


async def test_lever(page: Page, ats: MockATS) -> None:
    await page.goto(ats.url("lever"))
    fields = await extract_fields(page)

    assert summary(fields) == [
        ("Resume/CV", "file", True),
        ("Full name", "text", True),
        ("Email", "email", True),
        ("Phone", "text", False),
        ("Current location", "text", True),
        ("Current company", "text", False),
        ("LinkedIn URL", "text", False),
        ("GitHub URL", "text", False),
        ("Portfolio URL", "text", False),
        ("Are you authorized to work lawfully in the United States?", "radio", True),
        ("Which languages have you used in production?", "checkbox", False),
        ("What is your expected graduation date?", "text", True),
        ("What interests you about working on our platform team?", "textarea", True),
        ("How did you hear about us?", "select", False),
        ("Gender", "select", False),
        ("Race", "select", False),
        ("Veteran status", "select", False),
        ("Add a cover letter or anything else you want to share.", "textarea", False),
    ]
    fields_by = by_label(fields)
    assert fields_by["Full name"].key == 'input[name="name"]'
    authorized = fields_by["Are you authorized to work lawfully in the United States?"]
    # The card's UUID is matched around, in case it's one that changes between loads.
    assert authorized.key == 'input[type=radio][name^="cards["][name$="][field0]"]'
    assert authorized.options == ["Yes", "No"]
    assert authorized.section == "Backend questions"
    # The "Select ..." placeholder isn't an option.
    assert fields_by["Gender"].options == ["Male", "Female", "Decline to self-identify"]
    assert fields_by["Gender"].section is not None
    assert fields_by["Gender"].section.startswith("U.S. Equal Employment Opportunity")


async def test_ashby(page: Page, ats: MockATS) -> None:
    await page.goto(ats.url("ashby"))
    fields = await extract_fields(page)

    assert summary(fields) == [
        ("Autofill from resume", "file", False),
        ("Name", "text", True),
        ("Email", "email", True),
        ("Phone Number", "tel", False),
        ("Resume", "file", True),
        ("LinkedIn Profile", "url", False),
        ("Are you legally authorized to work in the United States?", "radio", True),
        (
            "Will you now or in the future require visa sponsorship to work in the United States?",
            "radio",
            True,
        ),
        ("GPA", "text", False),
        ("Which team are you most interested in?", "radio", True),
        ("Is there anything else you'd like us to know?", "textarea", False),
        ("Gender", "radio", False),
        ("Veteran Status", "select", False),
        (
            "I agree to Acme Robotics processing my personal data as described in the privacy "
            "notice.",
            "checkbox",
            True,
        ),
    ]
    fields_by = by_label(fields)
    yes_no = fields_by["Are you legally authorized to work in the United States?"]
    assert yes_no.options == ["Yes", "No"]
    assert await page.locator(yes_no.key).locator("button").count() == 2
    assert fields_by["GPA"].help_text == "As it appears on your transcript."
    team = fields_by["Which team are you most interested in?"]
    assert team.options == ["Infrastructure", "Developer Experience", "Data Platform"]
    assert (
        fields_by["Gender"].section == "U.S. Equal Employment Opportunity Commission (EEOC) Survey"
    )


async def test_every_key_finds_its_control_again(page: Page, ats: MockATS) -> None:
    for name in ("greenhouse", "lever", "ashby"):
        await page.goto(ats.url(name))
        for field in await extract_fields(page):
            count = await page.locator(field.key).count()
            expected = len(field.options) if field.kind in ("radio", "checkbox") else 1
            if field.kind == "radio" and field.key.startswith("#"):
                expected = 1
            assert count == expected, (name, field.key)


async def test_current_values_are_read_back(page: Page, ats: MockATS) -> None:
    await page.goto(ats.url("greenhouse"))
    await page.fill("#first_name", "Jordan")
    await page.click("#gender")
    await page.click("[role=option]:text-is('Female')")
    await page.check("#question_32541508_2")
    await page.set_input_files("#resume", files=[_pdf()])

    fields_by = by_label(await extract_fields(page))
    assert fields_by["First Name"].current_value == "Jordan"
    assert fields_by["Gender"].current_value == "Female"
    assert fields_by["Which offices could you work from?"].current_value == ["Boston"]
    assert fields_by["Resume/CV"].current_value == ["resume.pdf"]

    await page.goto(ats.url("ashby"))
    await page.click("._yesno_hkyf8_143 >> nth=0 >> text=No")
    fields_by = by_label(await extract_fields(page))
    assert fields_by["Are you legally authorized to work in the United States?"].current_value == (
        "No"
    )


def _pdf() -> FilePayload:
    return FilePayload(name="resume.pdf", mimeType="application/pdf", buffer=b"%PDF-1.4 mock")


async def test_keys_survive_ids_that_change_on_every_load(page: Page, ats: MockATS) -> None:
    keys = []
    for _ in range(2):
        await page.goto(ats.url("fresh_ids"))
        fields = await extract_fields(page)
        assert [f.label for f in fields] == [
            "Gender",
            "Open to relocating?",
            "Need sponsorship?",
            "I agree",
            "Only an id",
        ]
        for field in fields:
            expected = len(field.options) if field.kind == "radio" else 1
            assert await page.locator(field.key).count() == expected, field.key
        keys.append([f.key for f in fields])
    assert keys[0] == keys[1]
    assert keys[0][0] == 'input[type=radio][name$="__systemfield_eeoc_gender"]'
    assert keys[0][1] == 'input[type=radio][name$="_fa8724a5-0000-4000-8000-00000000aaaa"]'


async def test_a_lone_custom_question_is_keyed_by_its_own_uuid(page: Page, ats: MockATS) -> None:
    # Any other "_" radio name turning up in one load would change a key matched around both.
    await page.goto(ats.url("fresh_ids_one_question"))
    [field] = await extract_fields(page)
    assert field.key == 'input[type=radio][name$="_fa8724a5-0000-4000-8000-00000000aaaa"]'


async def test_a_dropdown_button_that_would_submit_its_form_is_never_opened(page: Page) -> None:
    # Without type="button", a button in a form is that form's submit.
    await page.set_content(
        """<form onsubmit="window.sent = (window.sent || 0) + 1; return false">
          <label for=a>Country</label><button id=a aria-haspopup=listbox>Select One</button>
          <label for=b>State</label>
          <button id=b type=button aria-haspopup=listbox>Select One</button>
          <label>Name <input name=name></label>
        </form>"""
    )
    fields = await extract_fields(page)

    assert [f.label for f in fields] == ["State", "Name"]
    assert await page.evaluate("() => window.sent || 0") == 0


async def test_a_dropdown_that_only_ever_says_select_one_is_given_up_on(page: Page) -> None:
    await page.set_content(
        """<label for=a>Speaking</label>
        <button id=a type=button aria-haspopup=listbox onclick="document.body.insertAdjacentHTML(
          'beforeend', '<ul role=listbox><li role=option>Select One</li></ul>')">Select One</button>
        <script>addEventListener("keydown", (e) =>
          e.key === "Escape" && document.querySelector("ul").remove());</script>"""
    )
    loop = asyncio.get_running_loop()
    start = loop.time()
    [field] = await extract_fields(page)

    assert field.options == ["Select One"]
    assert 9 < loop.time() - start < 13


async def test_help_text_skips_a_placeholder_but_keeps_a_real_describedby(page: Page) -> None:
    await page.set_content(
        """<label for=a>Team</label>
        <input id=a role=combobox aria-describedby="react-select-a-placeholder">
        <div id=react-select-a-placeholder>Select...</div>
        <div id=a-description>Pick the team you want.</div>
        <label for=b>Level</label>
        <input id=b role=combobox aria-describedby="react-select-b-placeholder b-note">
        <div id=react-select-b-placeholder>Select...</div>
        <div id=b-note>Most people pick junior.</div>"""
    )
    fields = by_label(await extract_fields(page))

    assert fields["Team"].help_text == "Pick the team you want."
    assert fields["Level"].help_text == "Most people pick junior."
