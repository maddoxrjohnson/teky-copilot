"""A Greenhouse form embedded in a company's careers page: it is filled inside its iframe."""

import html
import re
from pathlib import Path
from typing import Any

import pytest
from playwright.async_api import Browser, Locator, Page, Route

from teky.apply import form
from teky.apply.adapters import POSTING_CLOSED, adapter_for
from teky.apply.adapters.base import CAPTCHA_AFTER_SUBMIT, CODE_REQUESTED, SubmitResult
from teky.apply.adapters.boards import GreenhouseAdapter
from teky.apply.adapters.choices import scrolled_to, set_checked
from teky.apply.browser import _TRACES, application_session, masked_screenshot
from teky.apply.form import FormField
from teky.apply.sheet import Documents
from tests.apply.mock_ats import CAPTURES, LOCAL
from tests.apply.test_adapters import EMAIL_CODE_FORM, PDF_BYTES, answer
from tests.fakes import no_pause

pytestmark = pytest.mark.browser

COMPANY = "https://careers.acme-robotics.example/jobs/1"
EMBED = "https://job-boards.greenhouse.io/embed/job_app?for=acme&token=1"
CHAT = "https://widgets.chat.example/embed/frame?id=1"
SHELL = (
    '<h1>Careers</h1><input type="search" placeholder="Search..." aria-label="Search">'
    '<div id="grnhse_app"><iframe id="grnhse_iframe" src="{src}"></iframe></div>'
)


def capture(name: str) -> tuple[str, str]:
    folder = CAPTURES / name
    outer = (folder / "page-1.html").read_text()
    assert 'src="page-1.frame-1.html"' in outer
    return outer.replace('src="page-1.frame-1.html"', f'src="{EMBED}"'), (
        folder / "page-1.frame-1.html"
    ).read_text()


async def serve(
    page: Page, outer: str, inner: str, *, inner_host: str = "greenhouse", status: int = 200
) -> list[str]:
    """The company page and its frame, each on its own host, so the frame is cross-origin the
    way it is live. Returns the URLs the page itself was navigated to."""

    async def abort(route: Route) -> None:
        await route.abort()

    async def company(route: Route) -> None:
        await route.fulfill(status=status, content_type="text/html", body=outer)

    async def frame(route: Route) -> None:
        await route.fulfill(content_type="text/html", body=inner)

    top: list[str] = []
    page.on(
        "request",
        lambda r: (
            top.append(r.url) if r.is_navigation_request() and r.frame == page.main_frame else None
        ),
    )
    await page.route("**/*", abort)
    await page.route("https://careers.acme-robotics.example/**", company)
    host = "job-boards.greenhouse.io" if inner_host == "greenhouse" else "widgets.chat.example"
    await page.route(f"https://{host}/**", frame)
    return top


def labelled(fields: list[FormField], pattern: str) -> FormField:
    [found] = [f for f in fields if re.search(pattern, f.label, re.IGNORECASE)]
    return found


async def test_an_embedded_greenhouse_form_is_filled_inside_its_frame(
    page: Page, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def no_menus(*_: object) -> list[str]:
        return []

    # The capture has no scripts: its dropdowns never open, and each waits out its timeout.
    monkeypatch.setattr(form, "_probe_options", no_menus)
    outer, inner = capture("greenhouse-embedded")
    top = await serve(page, outer, inner)
    adapter = adapter_for(COMPANY, pace=no_pause)
    await adapter.open(page, COMPANY)

    fields = await adapter.fields(page)
    labels = {f.label for f in fields}
    assert {"First Name", "Email"} <= labels
    assert any(re.search(r"resume", label, re.IGNORECASE) for label in labels)
    assert not any(re.search(r"search", label, re.IGNORECASE) for label in labels)

    resume = tmp_path / "Jordan_Rivera_Resume.pdf"
    resume.write_bytes(PDF_BYTES)
    first = labelled(fields, r"^first name")
    email = labelled(fields, r"^email")
    report = await adapter.fill(
        page,
        [answer(first.key, "Jordan"), answer(email.key, "jordan@example.com")],
        Documents(resume=resume),
        fields=fields,
    )
    assert report.ok, report.fields

    [child] = [f for f in page.frames if f != page.main_frame]
    assert await child.locator(first.key).input_value() == "Jordan"
    assert page.main_frame.url == COMPANY
    # The frame is never opened as a page of its own.
    assert top == [COMPANY]


def wrapped(src: str) -> str:
    """The company page the way a site builder's Embed block draws it: the whole snippet
    sits in an iframe with a srcdoc, one frame above the Greenhouse one."""
    return (
        '<h1>Careers</h1><iframe srcdoc="'
        + html.escape(SHELL.format(src=src), quote=True)
        + '" style="width:100%;height:4000px;border:none"></iframe>'
    )


async def test_an_embed_inside_a_srcdoc_wrapper_is_filled_inside_its_frame(
    page: Page, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def no_menus(*_: object) -> list[str]:
        return []

    monkeypatch.setattr(form, "_probe_options", no_menus)
    inner = capture("greenhouse-embedded")[1]
    top = await serve(page, wrapped(EMBED), inner)
    adapter = adapter_for(COMPANY, pace=no_pause)
    await adapter.open(page, COMPANY)

    fields = await adapter.fields(page)
    assert {"First Name", "Email"} <= {f.label for f in fields}
    first = labelled(fields, r"^first name")
    report = await adapter.fill(page, [answer(first.key, "Jordan")], Documents(), fields=[first])
    assert report.ok, report.fields

    [child] = [f for f in page.frames if GreenhouseAdapter.matches(f.url)]
    assert await child.locator(first.key).input_value() == "Jordan"
    assert page.main_frame.url == COMPANY
    assert top == [COMPANY]


async def test_a_chat_widget_inside_a_srcdoc_wrapper_is_not_filled(
    page: Page, monkeypatch: pytest.MonkeyPatch
) -> None:
    inner = capture("greenhouse-embedded")[1]
    await serve(page, wrapped(CHAT), inner, inner_host="chat")
    adapter = adapter_for(COMPANY, pace=no_pause)
    monkeypatch.setattr(adapter, "form_timeout_ms", 500)
    await adapter.open(page, COMPANY)

    assert "First Name" not in {f.label for f in await adapter.fields(page)}
    [child] = [f for f in page.frames if f.url == CHAT]
    assert await child.locator("#first_name").input_value() == ""


async def test_an_apply_link_to_the_embed_is_not_followed(page: Page) -> None:
    outer = f'<a href="{EMBED}">Apply</a>' + SHELL.format(src=EMBED)
    top = await serve(page, outer, EMAIL_CODE_FORM)
    adapter = adapter_for(COMPANY, pace=no_pause)
    await adapter.open(page, COMPANY)

    [name] = await adapter.fields(page)
    report = await adapter.fill(page, [answer(name.key, "Sam")], Documents(), fields=[name])
    assert report.ok, report.fields

    [child] = [f for f in page.frames if f != page.main_frame]
    assert await child.locator(name.key).input_value() == "Sam"
    assert page.main_frame.url == COMPANY
    assert top == [COMPANY]


async def test_a_form_drawn_only_after_apply_is_filled_inside_its_frame(
    page: Page, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def no_menus(*_: object) -> list[str]:
        return []

    monkeypatch.setattr(form, "_probe_options", no_menus)
    outer, inner = capture("greenhouse-embedded-behind-apply")
    top = await serve(page, outer, inner)
    adapter = adapter_for(COMPANY, pace=no_pause)
    await adapter.open(page, COMPANY)

    fields = await adapter.fields(page)
    assert {"First Name", "Email"} <= {f.label for f in fields}
    first = labelled(fields, r"^first name")
    report = await adapter.fill(page, [answer(first.key, "Jordan")], Documents(), fields=fields)
    assert report.ok, report.fields

    [child] = [f for f in page.frames if f != page.main_frame]
    assert await child.locator(first.key).input_value() == "Jordan"
    assert page.main_frame.url == COMPANY
    assert top == [COMPANY]


async def test_a_form_in_a_hidden_tab_is_revealed_and_filled_inside_its_frame(
    page: Page, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def no_menus(*_: object) -> list[str]:
        return []

    monkeypatch.setattr(form, "_probe_options", no_menus)
    outer, inner = capture("greenhouse-embedded-behind-tab")
    top = await serve(page, outer, inner)
    adapter = adapter_for(COMPANY, pace=no_pause)
    monkeypatch.setattr(adapter, "form_timeout_ms", 3000)
    await adapter.open(page, COMPANY)

    fields = await adapter.fields(page)
    assert {"First Name", "Email"} <= {f.label for f in fields}
    first = labelled(fields, r"^first name")
    report = await adapter.fill(page, [answer(first.key, "Jordan")], Documents(), fields=fields)
    assert report.ok, report.fields

    [child] = [f for f in page.frames if f.url == EMBED]
    assert await child.locator(first.key).input_value() == "Jordan"
    assert page.main_frame.url == COMPANY
    assert top == [COMPANY]


async def test_an_embed_clipped_by_a_collapsed_wrapper_is_revealed_and_takes_clicks(
    page: Page, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def no_menus(*_: object) -> list[str]:
        return []

    monkeypatch.setattr(form, "_probe_options", no_menus)
    outer, inner = capture("greenhouse-embedded-collapsed-apply")
    top = await serve(page, outer, inner)
    adapter = adapter_for(COMPANY, pace=no_pause)
    monkeypatch.setattr(adapter, "form_timeout_ms", 3000)
    await adapter.open(page, COMPANY)

    assert "is-revealed" in (await page.locator(".apply-form").get_attribute("class") or "")
    [child] = [f for f in page.frames if f.url == EMBED]
    await child.locator("#question_70490782").click(timeout=3000)
    fields = await adapter.fields(page)
    labelled(fields, r"^are you legally authorized to work in the us")
    assert top == [COMPANY]


async def test_a_shown_embed_still_skips_the_page_apply_button(page: Page) -> None:
    outer = SHELL.format(src=EMBED) + '<button onclick="window.pressed = true">Apply Now</button>'
    await serve(page, outer, EMAIL_CODE_FORM)
    adapter = adapter_for(COMPANY, pace=no_pause)
    await adapter.open(page, COMPANY)

    assert await page.evaluate("window.pressed") is None
    assert await adapter.fields(page)


async def test_an_embed_in_a_roomy_overflow_hidden_wrapper_still_skips_the_page_apply_button(
    page: Page,
) -> None:
    outer = (
        f'<div style="overflow:hidden;height:900px">{SHELL.format(src=EMBED)}</div>'
        '<button onclick="window.pressed = true">Apply Now</button>'
    )
    await serve(page, outer, EMAIL_CODE_FORM)
    adapter = adapter_for(COMPANY, pace=no_pause)
    await adapter.open(page, COMPANY)

    assert await page.evaluate("window.pressed") is None
    assert await adapter.fields(page)


@pytest.mark.parametrize("position", ["absolute", "fixed"])
async def test_an_out_of_flow_embed_under_a_collapsed_wrapper_still_skips_the_page_apply_button(
    page: Page, position: str
) -> None:
    outer = (
        '<div style="position:relative;height:1200px"><div style="overflow:hidden;height:0">'
        '<div id="grnhse_app">'
        f'<iframe id="grnhse_iframe" src="{EMBED}" '
        f'style="position:{position};top:0;left:0;width:100%;height:1000px"></iframe>'
        "</div></div></div>"
        '<button onclick="window.pressed = true">Apply Now</button>'
    )
    await serve(page, outer, EMAIL_CODE_FORM)
    adapter = adapter_for(COMPANY, pace=no_pause)
    await adapter.open(page, COMPANY)

    assert await page.evaluate("window.pressed") is None
    [child] = [f for f in page.frames if f.url == EMBED]
    await child.locator("input[name=first_name]").click(timeout=3000)
    assert await adapter.fields(page)


@pytest.mark.parametrize(
    ("position", "wrapper"), [("fixed", "transform:translateX(0)"), ("absolute", "filter:blur(0)")]
)
async def test_an_out_of_flow_embed_clipped_by_its_containing_block_presses_the_page_apply_button(
    page: Page, monkeypatch: pytest.MonkeyPatch, position: str, wrapper: str
) -> None:
    # A transform or filter makes the collapsed wrapper the frame's containing block, so it clips.
    outer = (
        '<div style="position:relative;height:1200px">'
        f'<div style="overflow:hidden;height:0;{wrapper}">'
        '<div id="grnhse_app">'
        f'<iframe id="grnhse_iframe" src="{EMBED}" '
        f'style="position:{position};top:0;left:0;width:100%;height:1000px"></iframe>'
        "</div></div></div>"
        '<button onclick="window.pressed = true">Apply Now</button>'
    )
    await serve(page, outer, EMAIL_CODE_FORM)
    adapter = adapter_for(COMPANY, pace=no_pause)
    monkeypatch.setattr(adapter, "form_timeout_ms", 500)
    await adapter.open(page, COMPANY)

    assert await page.evaluate("window.pressed") is True


async def test_a_wrapped_embed_still_skips_the_page_apply_button(page: Page) -> None:
    outer = wrapped(EMBED) + '<button onclick="window.pressed = true">Apply Now</button>'
    await serve(page, outer, EMAIL_CODE_FORM)
    adapter = adapter_for(COMPANY, pace=no_pause)
    await adapter.open(page, COMPANY)

    assert await page.evaluate("window.pressed") is None
    assert await adapter.fields(page)


async def test_an_apply_link_to_the_embed_is_not_followed_before_the_frame_is_drawn(
    page: Page, monkeypatch: pytest.MonkeyPatch
) -> None:
    outer = f'<a href="{EMBED}">Apply</a><div id="grnhse_app"></div>'
    top = await serve(page, outer, EMAIL_CODE_FORM)
    adapter = adapter_for(COMPANY, pace=no_pause)
    monkeypatch.setattr(adapter, "form_timeout_ms", 500)
    await adapter.open(page, COMPANY)

    assert top == [COMPANY]
    assert page.main_frame.url == COMPANY


async def test_an_apply_link_to_a_hosted_greenhouse_posting_is_followed(page: Page) -> None:
    hosted = "https://job-boards.greenhouse.io/acme/jobs/1"
    top = await serve(page, f'<h1>Engineer</h1><a href="{hosted}">Apply</a>', EMAIL_CODE_FORM)
    adapter = adapter_for(COMPANY, pace=no_pause)
    await adapter.open(page, COMPANY)

    assert top == [COMPANY, hosted]


async def test_a_closed_embedded_posting_is_reported(page: Page) -> None:
    outer, inner = capture("greenhouse-embedded-closed")
    await serve(page, outer, inner)
    adapter = adapter_for(COMPANY, pace=no_pause)
    await adapter.open(page, COMPANY)

    assert POSTING_CLOSED in await adapter.detect_blockers(page)


@pytest.mark.parametrize("status", [404, 500, 503])
async def test_a_company_page_answering_an_error_around_a_working_frame_is_not_blocked(
    page: Page, status: int
) -> None:
    _, inner = capture("greenhouse-embedded")
    outer = f'<h1>Careers</h1><div id="grnhse_app"><iframe src="{EMBED}"></iframe></div>'
    await serve(page, outer, inner, status=status)
    adapter = adapter_for(COMPANY, pace=no_pause)
    await adapter.open(page, COMPANY)

    assert await adapter.fields(page)
    assert await adapter.detect_blockers(page) == []


async def test_a_frame_from_another_host_is_left_alone(
    page: Page, monkeypatch: pytest.MonkeyPatch
) -> None:
    outer, inner = capture("greenhouse-embedded")
    outer = outer.replace(EMBED, CHAT)
    await serve(page, outer, inner, inner_host="chat")
    adapter = adapter_for(COMPANY, pace=no_pause)
    monkeypatch.setattr(adapter, "form_timeout_ms", 500)
    await adapter.open(page, COMPANY)

    labels = {f.label for f in await adapter.fields(page)}
    assert "First Name" not in labels
    [child] = [f for f in page.frames if f != page.main_frame]
    assert await child.locator("#first_name").input_value() == ""


async def test_a_captcha_on_the_company_page_still_blocks(page: Page) -> None:
    outer, inner = capture("greenhouse-embedded")
    outer = outer.replace(
        "</body>", '<div class="g-recaptcha" style="height:80px">pick the buses</div></body>'
    )
    await serve(page, outer, inner)
    adapter = adapter_for(COMPANY, pace=no_pause)
    await adapter.open(page, COMPANY)

    assert "recaptcha challenge" in await adapter.detect_blockers(page)


async def test_a_captcha_in_the_frame_blocks(page: Page) -> None:
    outer, inner = capture("greenhouse-embedded")
    inner = inner.replace(
        "</body>", '<div class="g-recaptcha" style="height:80px">pick the buses</div></body>'
    )
    await serve(page, outer, inner)
    adapter = adapter_for(COMPANY, pace=no_pause)
    await adapter.open(page, COMPANY)

    assert "recaptcha challenge" in await adapter.detect_blockers(page)


async def test_a_sign_in_link_on_the_company_page_around_a_working_frame_is_not_a_wall(
    page: Page,
) -> None:
    # EDB's and Riot's careers pages: the site's own "Sign In" links, outside any <header>,
    # and no fields of their own because the form is in the frame.
    outer, inner = capture("greenhouse-embedded")
    outer = outer.replace(
        '<body class="reskin" style="--vh: 900px;">',
        '<body class="reskin" style="--vh: 900px;"><a href="/login">Sign In</a>'
        '<button type="button">Log in</button>',
    )
    await serve(page, outer, inner)
    adapter = adapter_for(COMPANY, pace=no_pause)
    await adapter.open(page, COMPANY)

    assert await adapter.detect_blockers(page) == []


async def test_a_sign_in_in_the_frame_still_blocks(page: Page) -> None:
    outer, inner = capture("greenhouse-embedded")
    inner = inner.replace(
        "</body>", '<label>Password <input type="password" name="password"></label></body>'
    )
    await serve(page, outer, inner)
    adapter = adapter_for(COMPANY, pace=no_pause)
    await adapter.open(page, COMPANY)

    assert "the form wants a login or a new account" in await adapter.detect_blockers(page)


async def test_a_clean_embedded_form_has_no_blockers(page: Page) -> None:
    outer, inner = capture("greenhouse-embedded")
    await serve(page, outer, inner)
    adapter = adapter_for(COMPANY, pace=no_pause)
    await adapter.open(page, COMPANY)

    assert await adapter.detect_blockers(page) == []


async def test_the_emailed_code_is_entered_and_submitted_inside_the_frame(page: Page) -> None:
    await serve(page, SHELL.format(src=EMBED), EMAIL_CODE_FORM)
    adapter = adapter_for(COMPANY, pace=no_pause)
    adapter.submit_timeout_s = 2
    await adapter.open(page, COMPANY)

    first = await adapter.submit(page)
    assert (first.confirmed, first.blocker) == (False, CODE_REQUESTED)
    assert await adapter.code_requested(page)
    assert not await adapter.confirmed(page)

    await adapter.enter_code(page, "gukTkqh1")
    second = await adapter.submit(page, after_code=True)
    assert second.confirmed
    assert await adapter.confirmed(page)


async def test_a_wrong_code_in_the_frame_leaves_the_code_step_up(page: Page) -> None:
    await serve(page, SHELL.format(src=EMBED), EMAIL_CODE_FORM)
    adapter = adapter_for(COMPANY, pace=no_pause)
    adapter.submit_timeout_s = 1
    await adapter.open(page, COMPANY)
    await adapter.submit(page)

    await adapter.enter_code(page, "WRONGxx1")
    result = await adapter.submit(page, after_code=True)
    assert (result.confirmed, result.blocker) == (False, CODE_REQUESTED)


async def test_the_trace_stays_off_while_the_code_sits_in_the_frames_boxes(
    browser: Browser, tmp_path: Path
) -> None:
    async with application_session(
        browser, tmp_path, "framed-code", trace=True, allowed_hosts=LOCAL
    ) as session:
        page = session.page
        await serve(page, SHELL.format(src=EMBED), EMAIL_CODE_FORM)
        adapter = adapter_for(COMPANY, pace=no_pause)
        adapter.submit_timeout_s = 2
        await adapter.open(page, COMPANY)
        await adapter.submit(page)

        await adapter.enter_code(page, "gukTkqh1")

        # The code is still in the frame's boxes, which the outer page's own inputs don't show.
        assert not _TRACES[id(session.context)].recording


async def test_a_screenshot_without_a_trace_masks_the_inputs_in_child_frames(
    browser: Browser, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with application_session(
        browser, tmp_path, "framed-shot", trace=True, allowed_hosts=LOCAL
    ) as session:
        page = session.page
        await serve(page, SHELL.format(src=EMBED), EMAIL_CODE_FORM)
        adapter = adapter_for(COMPANY, pace=no_pause)
        adapter.submit_timeout_s = 2
        await adapter.open(page, COMPANY)
        await adapter.submit(page)
        await adapter.enter_code(page, "gukTkqh1")

        masks: list[Locator] = []
        shoot = page.screenshot

        async def spy(**kwargs: Any) -> bytes:
            masks.extend(kwargs["mask"])
            return await shoot(**kwargs)

        monkeypatch.setattr(page, "screenshot", spy)
        assert await masked_screenshot(page, "framed") is not None
        # The frame's name box and its eight code boxes, and the outer search box.
        assert sum([await m.count() for m in masks]) >= 10


# A form whose Submit goes nowhere: no confirmation, no code step, no blocker of its own.
STILL_FORM = """
<form id="application-form" onsubmit="event.preventDefault()">
  <input name="first_name" value="Jordan">
  <button type="submit">Submit application</button>
</form>
"""


async def test_a_captcha_on_the_company_page_after_submit_is_reported(page: Page) -> None:
    outer = SHELL.format(src=EMBED) + (
        '<div class="g-recaptcha" style="height:80px">pick the buses</div>'
    )
    await serve(page, outer, STILL_FORM)
    adapter = adapter_for(COMPANY, pace=no_pause)
    adapter.submit_timeout_s = 1
    await adapter.open(page, COMPANY)

    result = await adapter.submit(page)
    assert (result.confirmed, result.blocker) == (False, CAPTCHA_AFTER_SUBMIT)


async def test_a_captcha_around_a_held_frame_reports_it_held(page: Page) -> None:
    outer = SHELL.format(src=EMBED) + (
        '<div class="g-recaptcha" style="height:80px">pick the buses</div>'
    )
    await serve(page, outer, STILL_FORM)
    adapter = adapter_for(COMPANY, pace=no_pause)
    adapter.submit_timeout_s = 1
    await adapter.open(page, COMPANY)

    result = await adapter.submit(page)
    assert result.blocker == CAPTCHA_AFTER_SUBMIT
    assert result.form_held


async def test_a_captcha_after_the_company_page_moves_is_not_held(page: Page) -> None:
    outer = SHELL.format(src=EMBED) + (
        '<div class="g-recaptcha" style="height:80px">pick the buses</div>'
    )
    await serve(page, outer, STILL_FORM)
    adapter = adapter_for(COMPANY, pace=no_pause)
    adapter.submit_timeout_s = 1
    await adapter.open(page, COMPANY)
    await page.evaluate("setTimeout(() => history.pushState({}, '', '#moved'), 200)")

    result = await adapter.submit(page)

    assert result.blocker == CAPTCHA_AFTER_SUBMIT
    assert not result.form_held


async def test_a_captcha_after_the_frame_is_gone_is_not_held(
    page: Page, monkeypatch: pytest.MonkeyPatch
) -> None:
    outer = SHELL.format(src=EMBED) + (
        '<div class="g-recaptcha" style="height:80px">pick the buses</div>'
    )
    await serve(page, outer, STILL_FORM)
    adapter = adapter_for(COMPANY, pace=no_pause)
    adapter.submit_timeout_s = 1
    await adapter.open(page, COMPANY)
    inner_submit = GreenhouseAdapter.submit

    async def then_the_frame_goes(
        self: GreenhouseAdapter, framed: Page, *, after_code: bool = False
    ) -> SubmitResult:
        # The inner form read as held, and only then does the company's page drop the frame.
        result = await inner_submit(self, framed, after_code=after_code)
        assert result.form_held
        await page.evaluate("document.querySelector('iframe').remove()")
        return result

    monkeypatch.setattr(GreenhouseAdapter, "submit", then_the_frame_goes)

    result = await adapter.submit(page)

    assert result.blocker == CAPTCHA_AFTER_SUBMIT
    assert not result.form_held


async def test_thanks_on_the_company_page_around_a_form_still_there_is_not_confirmed(
    page: Page,
) -> None:
    await serve(page, "<p>Thank you for your interest!</p>" + SHELL.format(src=EMBED), STILL_FORM)
    adapter = adapter_for(COMPANY, pace=no_pause)
    adapter.submit_timeout_s = 1
    await adapter.open(page, COMPANY)

    result = await adapter.submit(page)
    assert not result.confirmed
    assert not await adapter.confirmed(page)


async def test_a_box_drawn_by_its_label_is_ticked_inside_a_frame(page: Page) -> None:
    inner = (
        '<input type="checkbox" id="agree" style="width:1px;height:1px">'
        '<label for="agree">I agree</label>'
    )
    await page.set_content(f"<iframe srcdoc='{inner}'></iframe>")
    [child] = [f for f in page.frames if f != page.main_frame]
    box = child.locator("#agree")
    await box.wait_for(state="attached")

    await set_checked(box, True)
    assert await box.is_checked()


async def test_a_menu_choice_is_found_inside_a_frame(page: Page) -> None:
    inner = (
        "<div id=menu role=listbox>"
        '<div role=option aria-label="Job Board  not checked">'
        '<div data-automation-label="Job Board ">Job Board </div></div>'
        '<div role=option aria-label="Job Boards not checked">'
        '<div data-automation-label="Job Boards">Job Boards</div></div></div>'
    )
    await page.set_content(f"<iframe srcdoc='{inner}'></iframe>")
    [child] = [f for f in page.frames if f != page.main_frame]
    menu = child.locator("#menu")
    await menu.wait_for(state="attached")

    board = await scrolled_to(menu, "Job Board")
    assert (await board.inner_text()).strip() == "Job Board"
    boards = await scrolled_to(menu, "Job Boards")
    assert (await boards.inner_text()).strip() == "Job Boards"
