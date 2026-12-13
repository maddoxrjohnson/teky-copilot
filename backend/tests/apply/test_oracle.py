import asyncio
import dataclasses
import json
import time
from collections.abc import Callable, Sequence
from datetime import date, datetime
from pathlib import Path
from typing import Any

import pytest
from playwright.async_api import Page, Route

from teky.apply.adapters import adapter_for
from teky.apply.adapters.base import RESEND_S, FillError, FillReport, StepError
from teky.apply.adapters.oracle import (
    ORACLE_CAPTCHA,
    ORACLE_EMAIL_GATE,
    ORACLE_ESIGN,
    ORACLE_GATE_ERROR,
    ORACLE_INTERNAL,
    ORACLE_OWN_COUNTY,
    ORACLE_REFUSED,
    ORACLE_TERMS,
    ORACLE_UNDRAWN,
    OracleAdapter,
)
from teky.apply.answers import map_answers
from teky.apply.answers.llm import DraftAnswer, DraftAnswers
from teky.apply.entries import Job, School
from teky.apply.escalation import Reason, decide
from teky.apply.form import FormField
from teky.apply.profile import EEO, BankAnswer, Profile
from teky.apply.sheet import Answer, AnswerSheet, Documents, FileRef, Reused
from teky.llm.fake import FakeLLM
from teky.services.applying.filling import _fill_growing, _open
from teky.services.applying.refilling import _refill
from teky.services.security_codes import Resend
from tests.fakes import no_pause

CAPTURE = Path(__file__).parents[1] / "fixtures" / "captures" / "oracle-email-terms-gate"
JOB = "https://acme.fa.us2.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX/job/123"
GATE = f"{JOB}/apply/email"
# Oracle's Apply changes the route from script a moment after the click and draws the gate later,
# while the Apply button stays on the page.
DELAYED_GATE = """<html><body><button type="button" onclick="
  setTimeout(() => history.pushState({}, '', location.pathname + '/apply/email'), 300);
  setTimeout(() => document.body.insertAdjacentHTML('beforeend',
    '<form><input name=primary-email></form>'), 3000);
">Apply Now</button></body></html>"""


async def serve(page: Page, body: str, url: str = GATE) -> None:
    await page.route("**/*", lambda route: route.abort())
    await page.route(url, lambda route: route.fulfill(content_type="text/html", body=body))


FIXTURES = Path(__file__).parents[1] / "fixtures" / "ats" / "oracle"
NW_JOB = "https://lkvw.fa.us2.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_2/job/191008"
NW_GATE = f"{NW_JOB}/apply/email"
SINCLAIR_JOB = (
    "https://edyy.fa.us2.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_2002/job/17757"
)
SINCLAIR_GATE = f"{SINCLAIR_JOB}/apply/email"
TOKENS = "**/hcmRestApi/resources/latest/recruitingCEVerificationTokens"
EMAIL = "candidate@example.com"
# Oracle's own scripts don't load offline, so this plays their part on the captured pages: the
# gate posts what it holds to the verification endpoint and goes where the answer says, VERIFY
# posts the code, and the pagination Next opens the next section. Like Oracle, it changes the
# address at once and draws the new page a moment later, in the same document. Its stylesheet
# gives the terms box's drawn tick its size and, like Oracle's, hides an Add tile while its
# sub-form is open.
ORACLE_JS = """<style>
.apply-flow-input-checkbox__button {display: inline-block; width: 1em; height: 1em}
.profile-add-item--disabled {display: none}
</style>
<script>
const draw = (path) => {
  if (path !== location.pathname) history.pushState({}, '', path);
  setTimeout(async () => {
    const markup = await (await fetch(path)).text();
    document.body.innerHTML = new DOMParser().parseFromString(markup, 'text/html').body.innerHTML;
  }, 1500);
};
document.addEventListener('click', async (event) => {
  const button = event.target.closest('button');
  if (!button) return;
  const api = location.origin + '/hcmRestApi/resources/latest/recruitingCEVerificationTokens';
  const flow = location.pathname.replace(/\\/apply\\/.*$/, '/apply');
  const post = (body) => fetch(api, {method: 'POST', body: JSON.stringify(body)});
  if (button.matches('button[aria-label=Next][type=submit]')) {
    event.preventDefault();
    const terms = document.querySelector('#legal-disclaimer-checkbox');
    const response = await post({
      Email: document.querySelector('input[name=primary-email]').value,
      HoneyPot: document.querySelector('input[name=honey-pot]').value,
      Terms: terms ? terms.checked : null,
    });
    if (!response.ok) {
      // As Oracle's own script does, an email it knows as one of the employer's workers is
      // sent on to the employee sign-in as soon as the answer comes.
      if (await response.text() === 'ORA_IRC_INTERNAL_CANDIDATE') {
        const job = location.pathname.match(/job\\/(\\d+)/)[1];
        location.assign(location.origin + '/fscmUI/faces/deeplink?objType=IRC_RECRUITING'
          + '&action=ICE_JOB_DETAILS_RESP&objKey=pRequisitionNo=' + job + ';pCalledFrom=FUSESHELL');
      }
      return;
    }
    const answer = await response.json();
    draw(answer.ChallengeFlag === false ? flow + '/section/1' : location.pathname);
  } else if (button.matches('.apply-flow-dialog__button--primary')) {
    event.preventDefault();
    const boxes = [...document.querySelectorAll('.pin-code-input__input')];
    const response = await post({ShortCode: boxes.map((box) => box.value).join('')});
    if (response.ok) draw(flow + '/section/1');
  } else if (button.matches('[data-qa=applyFlowPaginationNextButton]')) {
    const section = Number(location.pathname.match(/section\\/(\\d+)/)[1]);
    draw(flow + '/section/' + (section + 1));
  }
}, true);
</script>"""


def fixture(name: str) -> str:
    return (FIXTURES / name).read_text().replace("</body>", f"{ORACLE_JS}</body>")


def answered(**changes: Any) -> dict[str, Any]:
    body: dict[str, Any] = json.loads(
        (FIXTURES / "lakeview-verification-draft-user.json").read_text()
    )
    return body | changes


async def serve_oracle(
    page: Page,
    pages: dict[str, list[str]],
    tokens: list[tuple[int, str]],
) -> list[dict[str, Any]]:
    """Serves each URL its fixtures in turn (the last one again after that) and answers each
    verification POST with the next (status, body); returns what was posted."""
    posted: list[dict[str, Any]] = []

    def pages_for(names: list[str]) -> Callable[[Route], Any]:
        queue = list(names)

        async def handler(route: Route) -> None:
            name = queue.pop(0) if len(queue) > 1 else queue[0]
            await route.fulfill(content_type="text/html", body=fixture(name))

        return handler

    async def verify(route: Route) -> None:
        posted.append(route.request.post_data_json)
        status, body = tokens[min(len(posted), len(tokens)) - 1]
        kind = "application/json" if body.startswith("{") else "text/html"
        await route.fulfill(status=status, content_type=kind, body=body)

    await page.route("**/*", lambda route: route.abort())
    for url, names in pages.items():
        await page.route(url, pages_for(names))
    await page.route(TOKENS, verify)
    return posted


def oracle(**kwargs: Any) -> OracleAdapter:
    return OracleAdapter(pace=no_pause, **{"page_timeout_ms": 5000, **kwargs})


@pytest.mark.browser
async def test_oracle_email_gate_stops_for_a_person(page: Page) -> None:
    await serve(page, (CAPTURE / "page-1.html").read_text())
    adapter = adapter_for(GATE, pace=no_pause)
    assert isinstance(adapter, OracleAdapter)

    await adapter.open(page, GATE)

    assert await adapter.detect_blockers(page) == [ORACLE_EMAIL_GATE]
    assert await adapter.fields(page) == []


@pytest.mark.browser
async def test_oracle_gate_not_drawn_yet_still_stops(
    page: Page, monkeypatch: pytest.MonkeyPatch
) -> None:
    await serve(page, '<html><body data-route="job-details.email-verification"></body></html>')
    monkeypatch.setattr(OracleAdapter, "form_timeout_ms", 500)
    adapter = OracleAdapter(pace=no_pause)

    await adapter.open(page, GATE)

    assert await adapter.detect_blockers(page) == [ORACLE_EMAIL_GATE]
    assert await adapter.fields(page) == []


@pytest.mark.browser
async def test_oracle_apply_that_moves_to_the_gate_later_stops_for_a_person(page: Page) -> None:
    await serve(page, DELAYED_GATE, JOB)
    adapter = OracleAdapter(pace=no_pause)

    await adapter.open(page, JOB)

    assert await adapter.detect_blockers(page) == [ORACLE_EMAIL_GATE]
    assert await adapter.fields(page) == []


@pytest.mark.browser
async def test_oracle_gate_form_stops_for_a_person_off_the_gate_url(page: Page) -> None:
    await serve(page, (CAPTURE / "page-1.html").read_text(), JOB)
    adapter = OracleAdapter(pace=no_pause)

    await adapter.open(page, JOB)

    assert await adapter.detect_blockers(page) == [ORACLE_EMAIL_GATE]
    assert await adapter.fields(page) == []


@pytest.mark.parametrize(
    "url",
    [
        "https://acme.fa.us2.oraclecloud.com/other/job/123",
        "https://careers.example.org/hcmUI/CandidateExperience/en/sites/CX/job/123/apply/email",
        "https://oraclecloud.com.example.org/hcmUI/CandidateExperience/en/sites/CX/job/1",
    ],
)
def test_only_oracle_candidate_experience_urls_get_the_oracle_adapter(url: str) -> None:
    assert adapter_for(url).name != "oracle"


def test_an_oracle_candidate_experience_url_gets_the_oracle_adapter() -> None:
    url = "https://acme.fa.us2.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX/job/123"
    assert adapter_for(url).name == "oracle"


@pytest.mark.browser
async def test_the_gate_types_the_email_leaves_the_honeypot_and_opens_the_form(
    page: Page,
) -> None:
    posted = await serve_oracle(
        page,
        {NW_GATE: ["lakeview-gate.html"], f"{NW_JOB}/apply/section/1": ["lakeview-step1.html"]},
        [(201, json.dumps(answered(ChallengeFlag=False, ConsumerResponse=None)))],
    )
    adapter = oracle(email=EMAIL)

    await adapter.open(page, NW_GATE)

    assert posted == [{"Email": EMAIL, "HoneyPot": "", "Terms": None}]
    assert page.url == f"{NW_JOB}/apply/section/1"
    assert await adapter.email_check(page) is None
    assert await adapter.detect_blockers(page) == []
    labels = {f.label for f in await adapter.fields(page)}
    assert {"First Name", "Last Name"} <= labels


@pytest.mark.browser
async def test_the_terms_box_is_ticked_only_when_settings_allow_it(page: Page) -> None:
    posted = await serve_oracle(
        page,
        {
            SINCLAIR_GATE: ["sinclair-gate.html"],
            f"{SINCLAIR_JOB}/apply/section/1": ["lakeview-step1.html"],
        },
        [(201, json.dumps(answered(ChallengeFlag=False)))],
    )
    adapter = oracle(email=EMAIL)

    await adapter.open(page, SINCLAIR_GATE)

    assert posted == []
    assert not await page.locator("#legal-disclaimer-checkbox").is_checked()
    assert await page.locator("input[name=primary-email]").input_value() == ""
    assert await adapter.detect_blockers(page) == [ORACLE_TERMS]

    ticking = oracle(email=EMAIL, tick_terms_boxes=True)
    await ticking.open(page, SINCLAIR_GATE)

    assert posted[0]["Terms"] is True
    assert posted[0]["Email"] == EMAIL


@pytest.mark.browser
async def test_a_refused_verification_stops_without_trying_again(page: Page) -> None:
    refused = '<!DOCTYPE HTML PUBLIC "-//W3C//DTD HTML 4.0 Draft//EN"><HTML><BODY>Forbidden'
    posted = await serve_oracle(page, {SINCLAIR_GATE: ["sinclair-gate.html"]}, [(403, refused)])
    adapter = oracle(email=EMAIL, tick_terms_boxes=True)

    await adapter.open(page, SINCLAIR_GATE)

    assert len(posted) == 1
    assert await adapter.email_check(page) is None
    assert await adapter.detect_blockers(page) == [ORACLE_REFUSED]
    assert await adapter.fields(page) == []


@pytest.mark.browser
async def test_an_email_oracle_knows_as_an_employees_stops_at_the_employee_sign_in(
    page: Page,
) -> None:
    posted = await serve_oracle(
        page, {NW_GATE: ["lakeview-gate.html"]}, [(400, "ORA_IRC_INTERNAL_CANDIDATE")]
    )
    sign_in = "/fscmUI/faces/deeplink"

    async def employee_sign_in(route: Route) -> None:
        # Oracle's sign-in takes a moment, and the gate stays in the window meanwhile.
        await asyncio.sleep(0.5)
        await route.fulfill(
            content_type="text/html",
            body="<form><input name=userid><input type=password name=password></form>",
        )

    await page.route(lambda url: sign_in in url, employee_sign_in)
    adapter = oracle(email=EMAIL)

    await adapter.open(page, NW_GATE)

    assert len(posted) == 1
    assert sign_in in page.url
    assert await adapter.detect_blockers(page) == [ORACLE_INTERNAL]


# Oracle keeps the gate's address for the code page.
CODE_PAGE = {
    NW_GATE: ["lakeview-gate.html", "lakeview-pin.html"],
    f"{NW_JOB}/apply/section/1": ["lakeview-step1.html"],
}


VERIFIED = (FIXTURES / "lakeview-verify-code.json").read_text()


@pytest.mark.browser
async def test_a_returning_candidate_gets_the_emailed_code_typed_in(page: Page) -> None:
    posted = await serve_oracle(page, CODE_PAGE, [(201, json.dumps(answered())), (201, VERIFIED)])
    asked: list[tuple[str, datetime]] = []

    async def code(tenant: str, since: datetime, *, reset: bool = False, **_: object) -> str | None:
        asked.append((tenant, since))
        return "482913"

    adapter = oracle(email=EMAIL)

    assert await _open(adapter, page, NW_GATE, code) is None

    assert [tenant for tenant, _ in asked] == ["lkvw.fa.us2.oraclecloud.com"]
    assert posted[1] == {"ShortCode": "482913"}
    assert page.url == f"{NW_JOB}/apply/section/1"
    assert await page.locator("h1", has_text="step 1 of 4").count() == 1
    assert await adapter.detect_blockers(page) == []


@pytest.mark.browser
async def test_no_emailed_code_stops_on_the_code_page(page: Page) -> None:
    posted = await serve_oracle(page, CODE_PAGE, [(201, json.dumps(answered()))])

    async def no_code(
        tenant: str, since: datetime, *, reset: bool = False, **_: object
    ) -> str | None:
        return None

    adapter = oracle(email=EMAIL)

    assert await _open(adapter, page, NW_GATE, no_code) is None

    assert len(posted) == 1
    assert await page.locator("#pin-code-1").count() == 1
    assert await adapter.detect_blockers(page) == [
        f"Oracle emailed a code to {EMAIL}; finish this one in your own browser"
    ]
    assert await adapter.fields(page) == []


# Notes when "Send New Code" is clicked; Oracle's own handler doesn't run offline.
COUNT_RESENDS = """() => {
  window.resent = [];
  document.addEventListener('click', (event) => {
    if (event.target.closest('button.pin-code-form__action-button')) window.resent.push(Date.now());
  }, true);
}"""


@pytest.mark.browser
async def test_with_no_code_oracle_is_asked_for_a_new_one_once(page: Page) -> None:
    await serve_oracle(page, CODE_PAGE, [(201, json.dumps(answered()))])
    adapter = oracle(email=EMAIL)
    asked: list[tuple[datetime, int | None, datetime | None, datetime | None]] = []

    async def reader(
        tenant: str,
        since: datetime,
        *,
        reset: bool = False,
        company: str = "",
        digits: int | None = None,
        resend: Resend | None = None,
    ) -> str | None:
        assert resend is not None
        await page.evaluate(COUNT_RESENDS)
        first = await resend()
        asked.append((since, digits, first, await resend()))
        return None

    assert await _open(adapter, page, NW_GATE, reader) is None

    [(since, digits, first, second)] = asked
    assert digits == 6
    assert first is not None
    assert since < first
    assert second is None
    [clicked_ms] = await page.evaluate("window.resent")
    assert first.timestamp() * 1000 <= clicked_ms
    assert await adapter.detect_blockers(page) == [
        f"Oracle emailed a code to {EMAIL}, but none Teky could use reached Gmail, even after it "
        "asked Oracle for a new one; finish this one in your own browser"
    ]


@pytest.mark.browser
async def test_a_hidden_send_new_code_button_is_a_plain_miss(page: Page) -> None:
    await serve_oracle(page, CODE_PAGE, [(201, json.dumps(answered()))])
    adapter = oracle(email=EMAIL)
    await adapter.open(page, NW_GATE)
    await page.evaluate(
        "document.querySelector('button.pin-code-form__action-button').style.display = 'none'"
    )

    assert await adapter.resend_code(page) is None
    assert await adapter.detect_blockers(page) == [
        f"Oracle emailed a code to {EMAIL}; finish this one in your own browser"
    ]


@pytest.mark.browser
async def test_a_send_new_code_click_that_cant_land_gives_up_within_its_reserved_time(
    page: Page,
) -> None:
    await serve_oracle(page, CODE_PAGE, [(201, json.dumps(answered()))])
    adapter = oracle(email=EMAIL, page_timeout_ms=30_000)
    await adapter.open(page, NW_GATE)
    # Something drawn over the button takes the click.
    await page.evaluate(
        "document.body.insertAdjacentHTML('beforeend', '<div style=\"position:fixed;inset:0;"
        "z-index:9999;background:white\"></div>')"
    )

    started = time.monotonic()
    assert await adapter.resend_code(page) is None
    assert time.monotonic() - started <= RESEND_S


@pytest.mark.browser
async def test_a_new_code_oracle_turns_down_is_reported_as_turned_down(page: Page) -> None:
    await serve_oracle(
        page, CODE_PAGE, [(201, json.dumps(answered())), (400, '{"title": "Bad Request"}')]
    )
    adapter = oracle(email=EMAIL)
    await adapter.open(page, NW_GATE)
    assert await adapter.resend_code(page) is not None

    with pytest.raises(FillError):
        await adapter.verify_email(page, "000000")

    assert await adapter.detect_blockers(page) == [
        f"Oracle emailed a code to {EMAIL}, but didn't take the new one Teky asked for and "
        "read from Gmail; finish this one in your own browser"
    ]


@pytest.mark.browser
async def test_a_code_oracle_turns_down_leaves_the_code_page_for_a_person(page: Page) -> None:
    await serve_oracle(
        page, CODE_PAGE, [(201, json.dumps(answered())), (400, '{"title": "Bad Request"}')]
    )
    adapter = oracle(email=EMAIL)
    await adapter.open(page, NW_GATE)

    with pytest.raises(FillError):
        await adapter.verify_email(page, "000000")

    assert await adapter.detect_blockers(page) == [
        f"Oracle emailed a code to {EMAIL}; finish this one in your own browser"
    ]


@pytest.mark.browser
async def test_without_an_email_to_type_the_gate_still_stops(page: Page) -> None:
    posted = await serve_oracle(page, {NW_GATE: ["lakeview-gate.html"]}, [])
    adapter = oracle()

    await adapter.open(page, NW_GATE)

    assert posted == []
    assert await adapter.detect_blockers(page) == [ORACLE_EMAIL_GATE]


@pytest.mark.browser
async def test_next_moves_from_one_section_to_the_next(page: Page) -> None:
    first = f"{NW_JOB}/apply/section/1"
    await serve_oracle(
        page,
        {first: ["lakeview-step1.html"], f"{NW_JOB}/apply/section/2": ["lakeview-step2.html"]},
        [],
    )
    adapter = oracle(email=EMAIL)
    await adapter.open(page, first)

    assert await adapter.next_step(page) is True

    assert page.url == f"{NW_JOB}/apply/section/2"
    assert await page.locator("h1", has_text="step 2 of 4").count() == 1


@pytest.mark.browser
async def test_an_error_oracle_shows_after_taking_the_email_is_quoted(page: Page) -> None:
    posted = await serve_oracle(
        page,
        {SINCLAIR_GATE: ["sinclair-gate.html", "sinclair-gate-403.html"]},
        [(201, json.dumps(answered(ChallengeFlag=None)))],
    )
    adapter = oracle(email=EMAIL, tick_terms_boxes=True)

    await adapter.open(page, SINCLAIR_GATE)

    assert len(posted) == 1
    assert await adapter.detect_blockers(page) == [
        f"{ORACLE_GATE_ERROR}: Something went wrong. Try again later.; "
        "finish this one in your own browser"
    ]


@pytest.mark.browser
async def test_a_captcha_on_the_email_page_stops_before_typing(page: Page) -> None:
    posted = await serve_oracle(page, {}, [])
    gate = fixture("lakeview-gate.html").replace(
        "<!-- ko if: isCaptchaEnable --><!-- /ko -->", '<iframe title="reCAPTCHA"></iframe>'
    )
    await page.route(NW_GATE, lambda route: route.fulfill(content_type="text/html", body=gate))
    adapter = oracle(email=EMAIL)

    await adapter.open(page, NW_GATE)

    assert posted == []
    assert await page.locator("input[name=primary-email]").input_value() == ""
    assert ORACLE_CAPTCHA in await adapter.detect_blockers(page)


STEP_1 = {f"{NW_JOB}/apply/section/1": ["lakeview-step1.html"]}
# Ahead of the fake's own listener: Next does nothing, or Oracle shows an error instead.
NEXT_IGNORED = """window.addEventListener('click', (event) => {
  if (event.target.closest('[data-qa=applyFlowPaginationNextButton]')) {
    event.stopImmediatePropagation();
    if (window.toast) document.body.insertAdjacentHTML('beforeend',
      '<li class="cx-notifications__item--error">Something went wrong. Try again later.</li>');
  }
}, true);"""


@pytest.mark.browser
@pytest.mark.parametrize(
    ("toast", "reason"),
    [
        (False, "Oracle didn't move on to the next section"),
        (True, "Oracle kept the page: Something went wrong. Try again later."),
    ],
)
async def test_next_that_stays_on_the_section_says_why(
    page: Page, toast: bool, reason: str
) -> None:
    first = f"{NW_JOB}/apply/section/1"
    await serve_oracle(page, STEP_1, [])
    adapter = oracle(email=EMAIL, page_timeout_ms=1500)
    await adapter.open(page, first)
    await page.evaluate(f"window.toast = {json.dumps(toast)}; {NEXT_IGNORED}")

    with pytest.raises(StepError) as raised:
        await adapter.next_step(page)

    assert str(raised.value) == reason
    assert page.url == first


@pytest.mark.browser
async def test_a_filled_last_step_still_waiting_for_his_signature_is_not_ready(
    page: Page, tmp_path: Path
) -> None:
    adapter = await step_four(page)

    problems = await _refill(
        adapter,
        page,
        [],
        AnswerSheet(answers=[], unanswered=[]),
        Documents(resume=tmp_path / "r.pdf"),
    )

    assert ORACLE_ESIGN in problems


@pytest.mark.browser
async def test_a_required_box_left_empty_after_filling_is_named(page: Page, tmp_path: Path) -> None:
    first = f"{NW_JOB}/apply/section/1"
    await serve_oracle(page, STEP_1, [])
    adapter = oracle(email=EMAIL)
    await adapter.open(page, first)
    first_name = next(f for f in await adapter.fields(page) if f.label == "First Name")

    assert await adapter.detect_blockers(page) == []
    await adapter.fill(page, [], Documents(resume=tmp_path / "r.pdf"), fields=[first_name])
    blockers = await adapter.detect_blockers(page)

    assert len(blockers) == 1
    assert "First Name" in blockers[0]
    assert "Last Name" in blockers[0]


@pytest.mark.browser
async def test_arriving_on_the_last_step_reads_it_before_anything_stops(page: Page) -> None:
    third = f"{NW_JOB}/apply/section/3"
    await serve_oracle(
        page,
        {third: ["lakeview-step3.html"], f"{NW_JOB}/apply/section/4": ["lakeview-step4.html"]},
        [],
    )
    adapter = oracle(email=EMAIL)
    await adapter.open(page, third)

    assert await adapter.next_step(page) is True

    assert await adapter.detect_blockers(page) == []


# Oracle's cx-select and address scripts, played offline on the captured step 1: the arrow
# opens a grid of rows a moment later, typing filters it, a row sets the box, Escape closes it
# (keeping anything typed). Line 1 suggests addresses as he types; picking one (or a ZIP) fills
# the boxes below it the way Oracle's ZIP lookup does, the ZIP at once and the rest later,
# taking the first county when the ZIP has several. Typing over County empties ZIP and City.
# With `geo`, rows are one tenant's (12-11): ZIP and City rows go on with the county (its
# bare name) and state ("00000, Springfield, Example, VA"), and the arrow shows `unfiltered`
# rows (the first few hundred of the country) until something is typed.
CX_JS = """(cfg) => {
  window.picked = [];
  window.typed = [];
  const box = (name) => document.querySelector(`input[name=${name}]`);
  const opened = new Map();
  const close = (input) => {
    document.getElementById(input.id + '-mock')?.remove();
    opened.delete(input);
  };
  const draw = (input, rows) => {
    if (!opened.has(input)) opened.set(input, input.value);
    let holder = document.getElementById(input.id + '-mock');
    if (!holder) {
      holder = document.createElement('div');
      holder.id = input.id + '-mock';
      input.closest('.cx-select-container').append(holder);
    }
    holder.innerHTML = `<div role="grid" id="${input.id}-listbox">` + rows.map((row) =>
      `<div role="row"><div role="gridcell" class="cx-select__list-item">` +
      `<span class="cx-select__list-item--content">${row}</span></div></div>`).join('') +
      '</div>';
  };
  const fill = (values) => {
    for (const [name, value] of Object.entries(values || {})) box(name).value = value;
  };
  const cascade = (values) => {
    const {postalCode, ...later} = values || {};
    if (postalCode !== undefined) box('postalCode').value = postalCode;
    setTimeout(() => fill(later), 400);
  };
  const suggest = (input) => input.classList.contains('cx-select-input--auto-suggest');
  box('country').value = 'United States';
  box('phoneNumber').value = '+1';
  document.addEventListener('click', (event) => {
    const toggle = event.target.closest('button[id$=-toggle-button]');
    if (toggle) {
      const input = document.getElementById(toggle.id.replace(/-toggle-button$/, ''));
      opened.set(input, input.value);
      const rows = (cfg.unfiltered || {})[input.name] || cfg.options[input.name] || [];
      setTimeout(() => draw(input, rows), 200);
      return;
    }
    const cell = event.target.closest('[role=gridcell]');
    if (!cell) return;
    const input = document.getElementById(cell.closest('[role=grid]').id.replace(/-listbox$/, ''));
    const text = cell.textContent;
    window.picked.push([input.name, text]);
    if (suggest(input)) cascade(cfg.picks[text]);
    else {
      // A row of a geography list sets the box to its first part, the ZIP or city.
      input.value = cfg.geo ? text.split(', ')[0] : text;
      if (input.name === 'postalCode') cascade(cfg.zips[text]);
    }
    close(input);
  }, true);
  document.addEventListener('input', (event) => {
    const input = event.target;
    if (input.matches('input[type=tel].phone-row__input')) {
      const d = input.value.replace(/\\D/g, '');
      if (d.length === 10) input.value = `(${d.slice(0, 3)}) ${d.slice(3, 6)}-${d.slice(6)}`;
      return;
    }
    if (!input.matches('.cx-select-input')) return;
    const typed = input.value.toLowerCase();
    if (!opened.has(input)) opened.set(input, input.value);
    window.typed.push(input.name);
    if (input.name === 'region1') fill({postalCode: '', city: ''});
    if (suggest(input)) {
      setTimeout(() => draw(input, typed ? cfg.suggestions : []), 300);
    } else {
      draw(input, (cfg.options[input.name] || []).filter((o) => o.toLowerCase().includes(typed)));
    }
  });
  document.addEventListener('keydown', (event) => {
    const input = event.target;
    if (event.key !== 'Escape' || !opened.has(input)) return;
    close(input);
  });
}"""
COUNTIES = ["Example County", "Other County"]
CASCADE = {"city": "Columbus", "region2": "OH", "region1": COUNTIES[0]}
STEP_1_JS = {
    "suggestions": ["1200 EXAMPLE AVE, COLUMBUS, OHIO", "1200 EXAMPLE AVE, COLUMBUS, OHIO, 43210"],
    "picks": {"1200 EXAMPLE AVE, COLUMBUS, OHIO, 43210": {"postalCode": "43210", **CASCADE}},
    "zips": {"43210": CASCADE, "43201": {**CASCADE, "region1": "Third County"}},
    "options": {
        "postalCode": ["43201", "43210"],
        "city": ["Columbus", "Columbus Grove"],
        "region2": ["OH", "OK"],
        "region1": COUNTIES,
        "country": ["United States", "United States Minor Outlying Islands"],
    },
}


async def step_one(page: Page, **changes: Any) -> OracleAdapter:
    first = f"{NW_JOB}/apply/section/1"
    await serve_oracle(page, STEP_1, [])
    adapter = oracle(email=EMAIL, settle_ms=1500)
    await adapter.open(page, first)
    await page.evaluate(CX_JS, STEP_1_JS | changes)
    return adapter


async def prepare(
    adapter: OracleAdapter, page: Page, profile: Profile, tmp_path: Path
) -> tuple[list[FormField], AnswerSheet, FillReport]:
    fields = await adapter.fields(page)
    sheet = await map_answers(fields, profile)
    report = await adapter.fill(
        page, sheet.answers, Documents(resume=tmp_path / "r.pdf"), fields=fields
    )
    return fields, sheet, report


async def shown(page: Page, name: str) -> str:
    return await page.locator(f"input[name={name}]").input_value()


def with_county(profile: Profile, county: str) -> Profile:
    return profile.model_copy(
        update={"answer_bank": [BankAnswer(patterns=["County"], answer=county)]}
    )


@pytest.mark.browser
async def test_step_one_fills_his_address_phone_and_saved_county(
    page: Page, profile: Profile, tmp_path: Path
) -> None:
    adapter = await step_one(page)

    fields, sheet, report = await prepare(
        adapter, page, with_county(profile, "Other County"), tmp_path
    )

    assert report.ok, report.mismatches
    county = next(f for f in fields if f.label == "County")
    assert sheet.answer_for(county.key) is not None
    assert await shown(page, "addressLine1") == profile.address.street
    assert await shown(page, "postalCode") == "43210"
    assert await shown(page, "city") == "Columbus"
    assert await shown(page, "region2") == "OH"
    # Oracle took the first county for his ZIP; his saved one is the second.
    assert await shown(page, "region1") == "Other County"
    assert await shown(page, "country") == "United States"
    assert await shown(page, "phoneNumber") == "+1"
    assert await page.locator("input[type=tel].phone-row__input").input_value() == "(555) 014-2290"
    assert await page.evaluate("window.picked") == [
        ["addressLine1", "1200 EXAMPLE AVE, COLUMBUS, OHIO, 43210"],
        ["region1", "Other County"],
    ]
    assert await adapter.detect_blockers(page) == []


@pytest.mark.browser
@pytest.mark.parametrize("required", [True, False])
async def test_without_a_saved_county_oracles_pick_is_not_his_answer(
    page: Page, profile: Profile, tmp_path: Path, required: bool
) -> None:
    adapter = await step_one(page)
    if not required:
        await page.locator("input[name=region1]").evaluate(
            """el => {
              el.removeAttribute('aria-required');
              const row = el.closest('.input-row');
              row.querySelector('.cx-select__label--required').remove();
              row.querySelector('label').classList.remove('input-row__label--required');
            }"""
        )

    # Read before filling, the way a prepare hands them to decide.
    fields, sheet, report = await prepare(adapter, page, profile, tmp_path)

    county = next(f for f in fields if f.label == "County")
    assert county.required is required
    assert sheet.answer_for(county.key) is None
    # Left as Oracle's lookup put it: clearing it would empty the ZIP and City too.
    assert await shown(page, "region1") == COUNTIES[0]
    assert ["region1", COUNTIES[0]] not in await page.evaluate("window.picked")
    [flagged] = report.mismatches
    assert flagged.field_key == county.key
    assert "County" in (flagged.error or "")
    verdict = decide(fields, sheet, min_confidence=0.5)
    unanswered = [r.field_key for r in verdict.reasons if r.reason == Reason.REQUIRED_UNANSWERED]
    assert unanswered == ([county.key] if required else [])


@pytest.mark.browser
async def test_line_one_oracle_rewrites_is_reported_against_address_line_1(
    page: Page, profile: Profile, tmp_path: Path
) -> None:
    pick = STEP_1_JS["suggestions"][1]
    rewritten = {"addressLine1": "1200 EXAMPLE AVE", "postalCode": "43210", **CASCADE}
    adapter = await step_one(page, picks={pick: rewritten})

    _, _, report = await prepare(adapter, page, with_county(profile, "Other County"), tmp_path)

    [failed] = report.mismatches
    assert failed.label == "Address Line 1"
    assert failed.actual == "1200 EXAMPLE AVE"


@pytest.mark.browser
async def test_a_suggestion_with_another_zip_falls_back_to_picking_the_boxes(
    page: Page, profile: Profile, tmp_path: Path
) -> None:
    adapter = await step_one(
        page, suggestions=["1200 EXAMPLE AVE, COLUMBUS, OHIO, 43201"], picks={}
    )

    _, _, report = await prepare(adapter, page, with_county(profile, "Other County"), tmp_path)

    assert report.ok, report.mismatches
    picked = await page.evaluate("window.picked")
    assert picked[0] == ["postalCode", "43210"]
    assert ["addressLine1", "1200 EXAMPLE AVE, COLUMBUS, OHIO, 43201"] not in picked
    assert await shown(page, "addressLine1") == profile.address.street
    assert await shown(page, "postalCode") == "43210"
    assert await shown(page, "city") == "Columbus"
    assert await shown(page, "region2") == "OH"
    assert await shown(page, "region1") == "Other County"


@pytest.mark.browser
async def test_a_county_oracle_does_not_offer_is_a_fill_failure_not_a_near_pick(
    page: Page, profile: Profile, tmp_path: Path
) -> None:
    adapter = await step_one(page)

    fields, _, report = await prepare(adapter, page, with_county(profile, "Example"), tmp_path)

    county = next(f for f in fields if f.label == "County")
    [failed] = report.mismatches
    assert failed.field_key == county.key
    assert "County" in (failed.error or "")
    assert not [p for p in await page.evaluate("window.picked") if p[0] == "region1"]
    # Never typed into: that would have emptied the ZIP and City.
    assert "region1" not in await page.evaluate("window.typed")
    assert await shown(page, "region1") == COUNTIES[0]
    assert await shown(page, "postalCode") == "43210"
    assert await shown(page, "city") == "Columbus"


GEO_ZIPS = ["43210, Columbus, Example, OH", "43210, Columbus, Other, OH"]


def geo(zips: Sequence[str] = GEO_ZIPS) -> dict[str, Any]:
    """Step 1 with another tenant's lists; its line 1 is a plain box, so nothing suggests."""
    picks = [*zips, "43215, Columbus, Example, OH"]
    return {
        "geo": True,
        "suggestions": [],
        "unfiltered": {
            "postalCode": ["00501, Springfield, Example, NY"],
            "city": ["Aaron, Example, KY"],
        },
        "zips": {
            row: {"city": row.split(", ")[1], "region2": "OH", "region1": row.split(", ")[2]}
            for row in picks
        },
        "options": {
            **STEP_1_JS["options"],
            "postalCode": picks,
            # A place named bare ahead of the county (a Virginia city beside its county).
            "region1": ["Other", *COUNTIES],
            "city": [
                "Columbus, Example, OH",
                "Columbus, Other, OH",
                "Columbus, Third, GA",
            ],
        },
    }


@pytest.mark.browser
async def test_his_county_picks_his_zip_from_rows_that_name_the_county(
    page: Page, profile: Profile, tmp_path: Path
) -> None:
    adapter = await step_one(page, **geo())

    _, _, report = await prepare(adapter, page, with_county(profile, "Other County"), tmp_path)

    assert report.ok, report.mismatches
    # The row's bare "Other" isn't taken as his "Other County" in the County box itself, so
    # County is then picked from its own list by its full name.
    assert await page.evaluate("window.picked") == [
        ["postalCode", GEO_ZIPS[1]],
        ["region1", "Other County"],
    ]
    assert await shown(page, "postalCode") == "43210"
    assert await shown(page, "city") == "Columbus"
    assert await shown(page, "region2") == "OH"
    assert await shown(page, "region1") == "Other County"


@pytest.mark.browser
async def test_a_zip_oracle_lists_once_is_picked_and_the_county_it_brings_is_flagged(
    page: Page, profile: Profile, tmp_path: Path
) -> None:
    adapter = await step_one(page, **geo(GEO_ZIPS[:1]))

    fields, _, report = await prepare(adapter, page, profile, tmp_path)

    county = next(f for f in fields if f.label == "County")
    [flagged] = report.mismatches
    assert (flagged.field_key, flagged.error) == (county.key, ORACLE_OWN_COUNTY)
    assert await page.evaluate("window.picked") == [["postalCode", GEO_ZIPS[0]]]
    assert await shown(page, "postalCode") == "43210"
    assert await shown(page, "city") == "Columbus"


@pytest.mark.browser
@pytest.mark.parametrize(
    ("zips", "why"),
    [
        (GEO_ZIPS, "more than once"),
        (["43210, Bexley, Example, OH"], "doesn't fit the rest of your address"),
        # His city is there, but as the county.
        (["43210, Bexley, Columbus, OH"], "doesn't fit the rest of your address"),
    ],
)
async def test_a_zip_row_his_answers_cant_single_out_is_never_picked(
    page: Page, profile: Profile, tmp_path: Path, zips: list[str], why: str
) -> None:
    adapter = await step_one(page, **geo(zips))

    _, _, report = await prepare(adapter, page, profile, tmp_path)

    failed = {f.label: f.error or "" for f in report.mismatches}
    assert set(failed) == {"ZIP Code", "City"}
    assert why in failed["ZIP Code"]
    assert all(row in failed["ZIP Code"] for row in zips)
    # Columbus, OH is in two counties too, and he saved none.
    assert "more than once" in failed["City"]
    assert [p[0] for p in await page.evaluate("window.picked")] == ["region2"]
    assert await shown(page, "region1") == ""


@pytest.mark.browser
async def test_oracle_fields_are_read_without_opening_its_lists(page: Page) -> None:
    adapter = await step_one(page)

    started = time.monotonic()
    fields = await adapter.fields(page)

    # The generic probe took about 29 s here.
    assert time.monotonic() - started < 15
    labels = {f.label for f in fields}
    assert {"ZIP Code", "County", "Phone Number"} <= labels
    # His profile import and the locked email are never his to fill here.
    assert "Import your profile from resume" not in labels
    assert "Email Address" not in labels
    assert "Use SMS for communication" not in labels


# Oracle puts up Submit (or Next) before it draws the section's blocks, and draws the address
# block in stages (an edel tenant, 12-12, ~0.8 s in all): the block's frame alone, Country behind
# a loading skeleton, then the address boxes behind theirs until the country's address format
# comes. Any list may sit behind a skeleton while its value loads. `start` is the stage the page
# is in when read; `after` ms later it is all drawn (never with None). With no country picked
# yet, no address boxes come; a tenant that hides Country draws the boxes with no Country box.
LATE_DRAWING = """(cfg) => {
  const form = document.querySelector('address-form-v2');
  const holder = form.parentElement;
  const country = form.querySelector('form-builder:not(.address-form)');
  const lines = form.querySelector('form-builder.address-form');
  const code = document.querySelector('input[name=phoneNumber]').closest('.cx-select-container');
  const drawn = [country.innerHTML, lines.innerHTML, code.innerHTML];
  const skeleton =
    '<div role="progressbar" aria-busy="true" class="skeleton cx-select--loading"></div>';
  const picked = () => { form.querySelector('input[name=country]').value = 'United States'; };
  if (cfg.start === 'list') code.innerHTML = skeleton;
  else if (cfg.start === 'countryless') country.remove();
  else lines.innerHTML = '';
  if (cfg.start === 'block') form.remove();
  if (cfg.start === 'country') country.innerHTML = skeleton;
  if (['lines', 'unasked', 'list'].includes(cfg.start)) picked();
  if (cfg.start === 'lines') lines.insertAdjacentHTML('beforebegin', '<address-form-skeleton>'
    + '<div class="skeleton address-form-element__skeleton"></div></address-form-skeleton>');
  if (cfg.after === null) return;
  setTimeout(() => {
    if (!form.isConnected) holder.append(form);
    country.innerHTML = drawn[0];
    picked();
    form.querySelector('address-form-skeleton')?.remove();
    lines.innerHTML = drawn[1];
    code.innerHTML = drawn[2];
  }, cfg.after);
}"""
ADDRESS_LABELS = {"Address Line 1", "ZIP Code", "City", "State", "County"}


async def late_step_one(
    page: Page, start: str, after: int | None = 1500, **kwargs: Any
) -> OracleAdapter:
    first = f"{NW_JOB}/apply/section/1"
    staged = f"<script>({LATE_DRAWING})({json.dumps({'start': start, 'after': after})})</script>"
    await serve(page, fixture("lakeview-step1.html").replace("</body>", f"{staged}</body>"), first)
    adapter = oracle(email=EMAIL, **kwargs)
    await adapter.open(page, first)
    return adapter


@pytest.mark.browser
@pytest.mark.parametrize("start", ["block", "country", "unasked", "lines", "list"])
async def test_boxes_oracle_draws_after_submit_is_up_are_read(page: Page, start: str) -> None:
    adapter = await late_step_one(page, start)

    fields = await adapter.fields(page)

    labels = {f.label for f in fields}
    assert ADDRESS_LABELS | {"Country", "Country code", "Last Name"} <= labels
    assert await adapter.detect_blockers(page) == []


@pytest.mark.browser
async def test_an_address_block_with_no_country_picked_is_read_without_waiting(
    page: Page,
) -> None:
    adapter = await late_step_one(page, "unpicked", after=None)

    started = time.monotonic()
    fields = await adapter.fields(page)

    assert time.monotonic() - started < 3
    labels = {f.label for f in fields}
    assert "Country" in labels
    assert not ADDRESS_LABELS & labels


@pytest.mark.browser
async def test_a_section_oracle_never_finishes_drawing_stops_for_a_person(page: Page) -> None:
    adapter = await late_step_one(page, "lines", after=None, page_timeout_ms=1500)

    fields = await adapter.fields(page)

    assert not ADDRESS_LABELS & {f.label for f in fields}
    assert await adapter.detect_blockers(page) == [ORACLE_UNDRAWN]


@pytest.mark.browser
async def test_a_section_still_undrawn_on_arrival_stops_though_it_draws_while_filled(
    page: Page,
) -> None:
    adapter = await late_step_one(page, "lines", after=2000, page_timeout_ms=1000)
    fields = await adapter.fields(page)

    async def fill(batch: list[FormField]) -> tuple[list[FormField], FillReport]:
        await page.locator(".address-form input").first.wait_for()
        return batch, FillReport(fields=[])

    await _fill_growing(adapter, page, fields, fill)

    assert ORACLE_UNDRAWN in await adapter.detect_blockers(page)


@pytest.mark.browser
async def test_a_skeleton_a_fill_brings_up_is_not_waited_on_or_stopped_for(page: Page) -> None:
    adapter = await late_step_one(page, "lines", after=0, page_timeout_ms=3000)
    fields = await adapter.fields(page)

    async def fill(batch: list[FormField]) -> tuple[list[FormField], FillReport]:
        # Like County behind a skeleton while Oracle looks the ZIP up.
        await page.evaluate(
            "document.querySelector('.address-form').insertAdjacentHTML('beforeend', "
            "'<div class=\"skeleton\"></div>')"
        )
        return batch, FillReport(fields=[])

    started = time.monotonic()
    await _fill_growing(adapter, page, fields, fill)

    assert time.monotonic() - started < 2.5
    assert await adapter.detect_blockers(page) == []


@pytest.mark.browser
async def test_address_boxes_with_country_hidden_are_read_without_waiting(page: Page) -> None:
    adapter = await late_step_one(page, "countryless", after=None, page_timeout_ms=3000)

    started = time.monotonic()
    fields = await adapter.fields(page)

    assert time.monotonic() - started < 2.5
    assert {f.label for f in fields} >= ADDRESS_LABELS
    assert await adapter.detect_blockers(page) == []


@pytest.mark.browser
async def test_a_section_that_never_settles_with_nothing_loading_is_read(page: Page) -> None:
    adapter = await late_step_one(page, "lines", after=0, page_timeout_ms=1500)
    await page.evaluate(
        "setInterval(() => { document.querySelector('input[name=lastName]').value = "
        "String(Date.now()); }, 50)"
    )

    fields = await adapter.fields(page)

    assert "Last Name" in {f.label for f in fields}
    assert await adapter.detect_blockers(page) == []


@pytest.mark.browser
async def test_a_box_redrawn_after_reading_is_reported_not_waited_on(
    page: Page, profile: Profile, tmp_path: Path
) -> None:
    adapter = await step_one(page)
    fields = await adapter.fields(page)
    sheet = await map_answers(fields, with_county(profile, "Other County"))
    # Oracle draws the address boxes again with new ids, as after a Country change.
    await page.locator("input[name=city]").evaluate("el => { el.id = 'city-99'; }")

    started = time.monotonic()
    report = await adapter.fill(
        page, sheet.answers, Documents(resume=tmp_path / "r.pdf"), fields=fields
    )

    assert time.monotonic() - started < 25
    [failed] = report.mismatches
    assert failed.label == "City"


# Oracle's Add sub-forms on step 2, played offline: a tile draws its captured sub-form below it
# and greys out until the form closes; the sub-form's lists behave like step 1's (Degree and
# School draw nothing until typed into). Like Oracle, the tile also puts an active card in the
# block's list while its form is open; Save closes the form and makes that card a saved one
# (a moment later), unless a required box is empty or `refuse` names the tile, and `lose` names
# tiles whose Save closes the form but keeps no card. Cancel takes the form and its card away.
# `openAfter` delays drawing the form; a card marked invalid is a draft Oracle still lists
# fields to fix on. A card's title is the Job Title or Major, as on the captured page; its
# subtitle is the employer or school and, on a line below in the same text, the dates entered
# ("05/2022 - 08/2024", "06/2025 - Present"), as Oracle's tile code builds it (read from its
# main-minimal.js, 12-12; no filled card was captured). `cards` are cards an earlier run saved.
STEP_2_JS = """(cfg) => {
  window.saved = [];
  window.cancelled = 0;
  const forms = {};
  for (const [qa, markup] of Object.entries(cfg.forms)) {
    const doc = new DOMParser().parseFromString(markup, 'text/html');
    const block = doc.querySelector(`.profile-item-container:has([data-qa=${qa}])`);
    forms[qa] = ['.profile-item-content', '.profile-item-footer']
      .map((part) => block.querySelector(part).outerHTML).join('');
  }
  const typeahead = ['contentItemId', 'educationalEstablishment'];
  const listOf = (input) => input.id.replace(/-\\d+$/, '');
  const blockOf = (el) => el.closest('.profile-item-container');
  const tileOf = (block) => block.querySelector('.profile-add-item');
  const qaOf = (block) => tileOf(block).querySelector('button').dataset.qa;
  const card = (block, [title, subtitle], active = false) => {
    let list = block.querySelector('.profile-item-list');
    if (!list) {
      list = document.createElement('div');
      list.className = 'profile-item-list';
      list.setAttribute('role', 'group');
      tileOf(block).before(list);
    }
    const tile = document.createElement('article');
    tile.className = 'apply-flow-profile-item-tile';
    if (active) tile.classList.add('apply-flow-profile-item-tile--active');
    tile.dataset.qa = qaOf(block).replace('add', 'profileItem');
    tile.innerHTML = '<div class="apply-flow-profile-item-tile__summary">'
      + '<div class="apply-flow-profile-item-tile__summary-content">'
      + `<div class="apply-flow-profile-item-tile__summary-title"><span>${title}</span></div>`
      + (subtitle ? '<div class="apply-flow-profile-item-tile__summary-subtitle"></div>' : '')
      + (active ? '<div class="apply-flow-profile-item-tile__summary-validation">'
        + '<span>Fields to fix: 1</span></div>' : '')
      + '</div></div>';
    // Knockout's text binding: the newline stays in the text.
    if (subtitle) tile.querySelector('[class$=summary-subtitle]').textContent = subtitle;
    list.append(tile);
    return tile;
  };
  for (const [qa, lines, invalid] of cfg.cards || []) {
    const saved = card(blockOf(document.querySelector(`[data-qa=${qa}]`)), lines);
    if (invalid) saved.classList.add('apply-flow-profile-item-tile--invalid');
  }
  const close = (block) => {
    block.querySelectorAll('.profile-item-content, .profile-item-footer')
      .forEach((el) => el.remove());
    tileOf(block).classList.remove('profile-add-item--disabled');
  };
  const active = (block) => block.querySelector('.apply-flow-profile-item-tile--active');
  const grid = (input, rows) => {
    let holder = document.getElementById(input.id + '-mock');
    if (!holder) {
      holder = document.createElement('div');
      holder.id = input.id + '-mock';
      input.closest('.cx-select-container').append(holder);
    }
    holder.innerHTML = `<div role="grid" id="${input.id}-listbox">` + rows.map((row) =>
      `<div role="row"><div role="gridcell" class="cx-select__list-item">` +
      `<span class="cx-select__list-item--content">${row}</span></div></div>`).join('') +
      '</div>';
  };
  const ungrid = (input) => document.getElementById(input.id + '-mock')?.remove();
  // A picked month and year as Oracle's tile shows them ("05/2022").
  const monthYear = ([month, year]) => month && year
    ? `${String(new Date(`${month} 1, 2000`).getMonth() + 1).padStart(2, '0')}/${year}` : '';
  const jobSubtitle = (entry) => {
    const [start, end] = [monthYear(entry.start), monthYear(entry.end)];
    const dates = !start ? end
      : entry.current ? `${start} - Present` : [start, end].filter(Boolean).join(' - ');
    return [entry.employer, dates].filter(Boolean).join('\\n');
  };
  const val = (block, selector) => block.querySelector(selector)?.value || '';
  const ticked = (block, selector) => !!block.querySelector(selector)?.checked;
  const read = (block) => block.querySelector('input[name=sourceName]') ? {
    source: val(block, 'input[name=sourceName]'),
  } : qaOf(block) === 'add129' ? {
    employer: val(block, 'input[name=employerName]'),
    title: val(block, 'input[name=jobTitle]'),
    start: [val(block, '[id^=month-startDate-]'), val(block, '[id^=year-startDate-]')],
    end: [val(block, '[id^=month-endDate-]'), val(block, '[id^=year-endDate-]')],
    current: ticked(block, '[id^=af-checkbox-currentJobFlag-]'),
  } : {
    school: val(block, 'input[name=educationalEstablishment]'),
    degree: val(block, 'input[name=contentItemId]'),
    major: val(block, 'input[name=major]'),
    level: block.querySelector('[data-qa=educationLevel] [aria-checked=true]')
      ?.textContent.trim() || '',
    graduated: ticked(block, '[id^=af-checkbox-graduatedFlag-]'),
  };
  document.addEventListener('click', (event) => {
    const toggle = event.target.closest('button[id$=-toggle-button]');
    if (toggle) {
      const input = document.getElementById(toggle.id.replace(/-toggle-button$/, ''));
      const rows = typeahead.includes(listOf(input)) ? [] : cfg.options[listOf(input)] || [];
      setTimeout(() => grid(input, rows), 200);
      return;
    }
    const cell = event.target.closest('[role=gridcell]');
    if (cell) {
      const id = cell.closest('[role=grid]').id.replace(/-listbox$/, '');
      const input = document.getElementById(id);
      input.value = cell.textContent;
      ungrid(input);
      return;
    }
    const pill = event.target.closest('button[role=radio]');
    if (pill) {
      pill.closest('[role=radiogroup]').querySelectorAll('[role=radio]')
        .forEach((p) => p.setAttribute('aria-checked', String(p === pill)));
      return;
    }
    const button = event.target.closest('button');
    const block = button && blockOf(button);
    if (!block) return;
    // Knockout's click binding keeps the sub-form's buttons from submitting the page.
    event.preventDefault();
    if (button.closest('.profile-add-item')) {
      if (tileOf(block).classList.contains('profile-add-item--disabled')) return;
      tileOf(block).classList.add('profile-add-item--disabled');
      setTimeout(() => {
        const unnamed = qaOf(block) === 'add129' ? 'Unnamed Job Title' : 'Unnamed Major';
        card(block, [unnamed], true);
        tileOf(block).insertAdjacentHTML('afterend', forms[qaOf(block)]);
      }, cfg.openAfter || 300);
    } else if (button.matches('.save-btn')) {
      const required = block.querySelector('input[aria-required=true]');
      if (!required.value.trim() || (cfg.refuse || []).includes(qaOf(block))) {
        required.closest('.input-row').classList.add('input-row--invalid');
        return;
      }
      const entry = read(block);
      const lines = entry.source !== undefined ? [entry.source] : entry.employer !== undefined
        ? [entry.title, jobSubtitle(entry)] : [entry.major, entry.school];
      const kept = !(cfg.lose || []).includes(qaOf(block));
      if (kept) window.saved.push(entry);
      const tile = active(block);
      close(block);
      setTimeout(() => {
        tile.remove();
        if (kept) card(block, lines);
      }, 300);
    } else if (button.matches('.cancel-btn')) {
      if ((cfg.stuck || []).includes(qaOf(block))) return;
      window.cancelled += 1;
      active(block)?.remove();
      close(block);
    }
  }, true);
  document.addEventListener('input', (event) => {
    const input = event.target;
    if (!input.matches('.cx-select-input')) return;
    const typed = input.value.toLowerCase();
    grid(input, (cfg.options[listOf(input)] || []).filter((o) => o.toLowerCase().includes(typed)));
  });
  document.addEventListener('keydown', (event) => {
    if (event.key === 'Escape' && event.target.matches('.cx-select-input')) ungrid(event.target);
  });
}"""
MONTHS = [
    "January", "February", "March", "April", "May", "June", "July", "August", "September",
    "October", "November", "December",
]  # fmt: skip
STEP_2_OPTIONS = {
    "month-startDate": MONTHS,
    "month-endDate": MONTHS,
    "year-startDate": [str(y) for y in range(date.today().year, 1949, -1)],
    "year-endDate": [str(y) for y in range(date.today().year, 1949, -1)],
    "contentItemId": [
        "Associates Degree",
        "Bachelor of Science in Nursing",
        "Bachelors Degree",
        "Bachelors Degree with Honours",
        "Masters Degree",
    ],
    "educationalEstablishment": [
        "Example State University",
        "Example State University Online",
        "Sample College of Art",
        "Westfield Technical Institute",
    ],
}
LAST_YEAR = date.today().year - 1
NEXT_YEAR = date.today().year + 1
JOBS = [
    Job(
        org="Example Labs",
        role="Software Engineering Intern",
        location=None,
        start=date(LAST_YEAR, 6, 1),
        end=None,
        current=True,
        description="",
    ),
    Job(
        org="Sample Diner",
        role="Line Cook",
        location=None,
        start=date(2022, 5, 1),
        end=date(2024, 8, 1),
        current=False,
        description="",
    ),
]


GRADUATES = date(NEXT_YEAR, 5, 1)


def school(name: str = "Example State University", *, end: date | None = GRADUATES) -> School:
    return School(
        name=name,
        other_names=(),
        degree="B.S. Computer Science",
        major="Computer Science",
        gpa=None,
        gpa_only_when_required=False,
        start=date(2023, 8, 1),
        end=end,
    )


async def step_two(
    page: Page, jobs: Sequence[Job] = (), schools: Sequence[School] = ()
) -> OracleAdapter:
    second = f"{NW_JOB}/apply/section/2"
    await serve_oracle(page, {second: ["lakeview-step2.html"]}, [])
    adapter = oracle(settle_ms=1500)
    adapter.use_resume(jobs, schools)
    await adapter.open(page, second)
    return adapter


async def play_step_two(page: Page, **cfg: Any) -> None:
    forms = {
        qa: (FIXTURES / f"lakeview-step2-{name}-form.html").read_text()
        for qa, name in (("add129", "experience"), ("add106", "education"))
    }
    await page.evaluate(STEP_2_JS, {"forms": forms, "options": STEP_2_OPTIONS, **cfg})


async def add_step_two(adapter: OracleAdapter, page: Page, tmp_path: Path) -> FillReport:
    assert await adapter.add_entries(page, {}) == []
    return await adapter.fill(page, [], Documents(resume=tmp_path / "r.pdf"), fields=[])


async def no_open_sub_form(page: Page) -> bool:
    return not await page.locator(".profile-item-content--form").count()


@pytest.mark.browser
async def test_step_two_adds_each_job_from_the_resume(page: Page, tmp_path: Path) -> None:
    adapter = await step_two(page, jobs=JOBS)
    await play_step_two(page)

    report = await add_step_two(adapter, page, tmp_path)

    assert report.ok, report.mismatches
    assert await page.evaluate("window.saved") == [
        {
            "employer": "Example Labs",
            "title": "Software Engineering Intern",
            "start": ["June", str(LAST_YEAR)],
            "end": ["", ""],
            "current": True,
        },
        {
            "employer": "Sample Diner",
            "title": "Line Cook",
            "start": ["May", "2022"],
            "end": ["August", "2024"],
            "current": False,
        },
    ]
    assert await no_open_sub_form(page)
    # Education and the blocks on later steps are left alone.
    assert await page.locator("article[data-qa=profileItem129]").count() == 2
    assert not await page.locator("article[data-qa=profileItem106]").count()


# The Experience block is drawn `after` ms late, behind a skeleton or with nothing in its place.
LATE_BLOCK_JS = """(cfg) => {
  const block = document.querySelector('.profile-item-container:has([data-qa=add129])');
  const mark = document.createElement('div');
  if (cfg.skeleton) mark.className = 'skeleton';
  block.replaceWith(mark);
  setTimeout(() => mark.replaceWith(block), cfg.after);
}"""


@pytest.mark.browser
@pytest.mark.parametrize(("skeleton", "after"), [(True, 1500), (False, 300)])
async def test_jobs_are_added_to_an_experience_block_oracle_draws_late(
    page: Page, tmp_path: Path, skeleton: bool, after: int
) -> None:
    adapter = await step_two(page, jobs=JOBS[:1])
    await play_step_two(page)
    await page.evaluate(LATE_BLOCK_JS, {"skeleton": skeleton, "after": after})

    report = await add_step_two(adapter, page, tmp_path)

    assert report.ok, report.mismatches
    assert [s["employer"] for s in await page.evaluate("window.saved")] == ["Example Labs"]
    assert await adapter.detect_blockers(page) == []


@pytest.mark.browser
@pytest.mark.parametrize(
    ("end", "graduated"), [(GRADUATES, False), (date(2021, 5, 1), True), (None, False)]
)
async def test_step_two_adds_his_school_with_its_degree_and_major(
    page: Page, tmp_path: Path, end: date | None, graduated: bool
) -> None:
    adapter = await step_two(page, schools=[school(end=end)])
    await play_step_two(page)

    report = await add_step_two(adapter, page, tmp_path)

    assert report.ok, report.mismatches
    assert await page.evaluate("window.saved") == [
        {
            "school": "Example State University",
            "degree": "Bachelors Degree",
            "major": "Computer Science",
            "level": "Bachelors Degree",
            # Ticked only once the resume's graduation date has passed.
            "graduated": graduated,
        }
    ]
    assert await no_open_sub_form(page)


@pytest.mark.browser
async def test_a_school_oracle_does_not_list_is_cancelled_not_a_look_alike(
    page: Page, tmp_path: Path
) -> None:
    adapter = await step_two(page, schools=[school("Sample College")])
    await play_step_two(page)

    report = await add_step_two(adapter, page, tmp_path)

    [failed] = report.mismatches
    assert "Sample College" in failed.label
    assert "Sample College" in (failed.error or "")
    assert await page.evaluate("window.saved") == []
    assert await page.evaluate("window.cancelled") == 1
    assert await no_open_sub_form(page)


@pytest.mark.browser
async def test_entries_already_saved_in_the_draft_are_not_added_again(
    page: Page, tmp_path: Path
) -> None:
    adapter = await step_two(page, jobs=JOBS, schools=[school()])
    await play_step_two(
        page,
        cards=[
            ["add129", ["Line Cook", "Sample Diner\n05/2022 - 08/2024"]],
            ["add129", ["Software Engineering Intern", f"Example Labs\n06/{LAST_YEAR} - Present"]],
            ["add106", ["Computer Science", "Example State University"]],
        ],
    )

    report = await add_step_two(adapter, page, tmp_path)

    assert report.ok, report.mismatches
    assert await page.evaluate("window.saved") == []


@pytest.mark.browser
async def test_jobs_saved_on_an_earlier_visit_are_known_by_oracles_own_cards(
    page: Page, tmp_path: Path
) -> None:
    # One employer's Oracle draft kept a job from the run before, and its card
    # (title, then "employer\nMM/YYYY - MM/YYYY") wasn't taken for it.
    adapter = await step_two(page, jobs=JOBS)
    await play_step_two(page)
    assert (await add_step_two(adapter, page, tmp_path)).ok
    again = oracle(settle_ms=1500)
    again.use_resume(JOBS, ())

    report = await add_step_two(again, page, tmp_path)

    assert report.ok, report.mismatches
    assert len(await page.evaluate("window.saved")) == 2


@pytest.mark.browser
async def test_a_card_naming_his_job_with_other_dates_is_not_taken_for_it(
    page: Page, tmp_path: Path
) -> None:
    adapter = await step_two(page, jobs=JOBS[1:])
    await play_step_two(page, cards=[["add129", ["Line Cook", "Sample Diner\n05/2021 - 08/2024"]]])

    report = await add_step_two(adapter, page, tmp_path)

    assert [(f.label, f.error) for f in report.mismatches] == [
        (
            "Experience: Sample Diner",
            "Oracle already lists 1 experience entries from an earlier visit; "
            "check that Sample Diner is among them",
        )
    ]
    assert await page.evaluate("window.saved") == []


# Cards that may not be his job, each reported rather than taken for it: (jobs, card, invalid).
NOT_HIS_CARDS = {
    "no dates": (JOBS[1:], ["Line Cook", "Sample Diner"], False),
    "dotted dates": (JOBS[1:], ["Line Cook", "Sample Diner\n05.2022 - 08.2024"], False),
    "year first": (JOBS[1:], ["Line Cook", "Sample Diner\n2022/05 - 2024/08"], False),
    "current, no Present": (
        JOBS[:1],
        ["Software Engineering Intern", f"Example Labs\n06/{LAST_YEAR}"],
        False,
    ),
    "Present, not current": (
        [dataclasses.replace(JOBS[1], end=None)],
        ["Line Cook", "Sample Diner\n05/2022 - Present"],
        False,
    ),
    "invalid": (JOBS[1:], ["Line Cook", "Sample Diner\n05/2022 - 08/2024"], True),
}


@pytest.mark.browser
@pytest.mark.parametrize("case", NOT_HIS_CARDS)
async def test_a_card_that_may_not_be_his_job_is_reported(
    page: Page, tmp_path: Path, case: str
) -> None:
    jobs, lines, invalid = NOT_HIS_CARDS[case]
    adapter = await step_two(page, jobs=jobs)
    await play_step_two(page, cards=[["add129", lines, invalid]])

    report = await add_step_two(adapter, page, tmp_path)

    [failed] = report.mismatches
    assert failed.error == (
        "Oracle already lists 1 experience entries from an earlier visit; "
        f"check that {jobs[0].org} is among them"
    )
    assert await page.evaluate("window.saved") == []


@pytest.mark.browser
async def test_a_sub_form_already_open_is_cancelled_before_his_entries_are_added(
    page: Page, tmp_path: Path
) -> None:
    adapter = await step_two(page, schools=[school()])
    await play_step_two(page)
    await page.locator("[data-qa=add106]").click()
    await page.locator(".profile-item-content--form").wait_for()

    report = await add_step_two(adapter, page, tmp_path)

    assert report.ok, report.mismatches
    assert [s["school"] for s in await page.evaluate("window.saved")] == [
        "Example State University"
    ]
    assert await page.evaluate("window.cancelled") == 1
    assert await no_open_sub_form(page)


@pytest.mark.browser
async def test_entries_are_reported_when_a_sub_form_already_open_will_not_cancel(
    page: Page, tmp_path: Path
) -> None:
    adapter = await step_two(page, schools=[school(), school("Sample College of Art")])
    await play_step_two(page, stuck=["add106"])
    await page.locator("[data-qa=add106]").click()
    await page.locator(".profile-item-content--form").wait_for()

    report = await add_step_two(adapter, page, tmp_path)

    assert [f.label for f in report.mismatches] == [
        "Education: Example State University",
        "Education: Sample College of Art",
    ]
    assert all("own browser" in (f.error or "") for f in report.mismatches)
    assert await page.evaluate("window.saved") == []


@pytest.mark.browser
async def test_two_stints_at_one_employer_are_both_added(page: Page, tmp_path: Path) -> None:
    later = dataclasses.replace(
        JOBS[0], start=date(2023, 6, 1), end=date(2023, 8, 1), current=False
    )
    adapter = await step_two(page, jobs=[JOBS[0], later])
    await play_step_two(page)

    report = await add_step_two(adapter, page, tmp_path)

    assert report.ok, report.mismatches
    assert [s["start"] for s in await page.evaluate("window.saved")] == [
        ["June", str(LAST_YEAR)],
        ["June", "2023"],
    ]


@pytest.mark.browser
async def test_an_entry_no_saved_card_matches_is_reported_not_added_or_dropped(
    page: Page, tmp_path: Path
) -> None:
    later = dataclasses.replace(
        JOBS[0], start=date(2023, 6, 1), end=date(2023, 8, 1), current=False
    )
    adapter = await step_two(page, jobs=[JOBS[0], later], schools=[school()])
    # One card for two stints at the same place, and a look-alike school.
    await play_step_two(
        page,
        cards=[
            ["add129", ["Software Engineering Intern", f"Example Labs\n06/{LAST_YEAR} - Present"]],
            ["add106", ["Computer Science", "Example State University Online"]],
        ],
    )

    report = await add_step_two(adapter, page, tmp_path)

    assert await page.evaluate("window.saved") == []
    assert [(f.label, f.error) for f in report.mismatches] == [
        (
            "Experience: Example Labs",
            "Oracle already lists 1 experience entries from an earlier visit; "
            "check that Example Labs is among them",
        ),
        (
            "Education: Example State University",
            "Oracle already lists 1 education entries from an earlier visit; "
            "check that Example State University is among them",
        ),
    ]
    assert len({f.field_key for f in report.mismatches}) == 2


@pytest.mark.browser
async def test_a_save_that_shows_no_new_card_asks_him_to_check(page: Page, tmp_path: Path) -> None:
    adapter = await step_two(page, jobs=JOBS[:1])
    await play_step_two(page, lose=["add129"])

    report = await add_step_two(adapter, page, tmp_path)

    [failed] = report.mismatches
    assert "check whether Oracle saved it" in (failed.error or "")
    assert await no_open_sub_form(page)


@pytest.mark.browser
async def test_a_sub_form_oracle_will_not_save_is_cancelled_and_reported(
    page: Page, tmp_path: Path
) -> None:
    adapter = await step_two(page, jobs=JOBS, schools=[school()])
    await play_step_two(page, refuse=["add129"])

    report = await add_step_two(adapter, page, tmp_path)

    assert [f.label for f in report.mismatches] == [
        "Experience: Example Labs",
        "Experience: Sample Diner",
    ]
    # Each its own key: the review page lists them by it.
    assert len({f.field_key for f in report.mismatches}) == 2
    assert await page.evaluate("window.cancelled") == 2
    assert await no_open_sub_form(page)
    # The school still goes in after the jobs fail.
    assert [s.get("school") for s in await page.evaluate("window.saved")] == [
        "Example State University"
    ]
    # Reported once, not again on the step's next batch.
    again = await adapter.fill(page, [], Documents(resume=tmp_path / "r.pdf"), fields=[])
    assert again.mismatches == []


STEP_3 = {f"{NW_JOB}/apply/section/3": ["lakeview-step3.html"]}
FIRST_QUESTION = (
    "Have you previously interviewed or been offered a position at Lakeview Health (including "
    "Nuvance Health, any current or former affiliates, or any predecessor organizations)?"
)
# Oracle's pill groups, played offline: a click checks the pill and unchecks the others in its
# group. The checked state wasn't captured (nothing was clicked); aria-checked="true" is assumed.
# With `icon`, the checked pill also gets a tick whose text is read out, the way some pill
# widgets draw one (not seen on Oracle). Like Oracle's questions JSON says, "Yes" to the first
# question draws its required "If yes, please provide details." box under it; its markup is the
# captured Last Name row's, as no details box was drawn when captured.
PILLS_JS = """(cfg) => document.addEventListener('click', (event) => {
  const pill = event.target.closest('button.cx-select-pill-section[role=radio]');
  if (!pill) return;
  for (const other of pill.closest('ul').querySelectorAll('button[role=radio]')) {
    other.setAttribute('aria-checked', String(other === pill));
    other.querySelector('.tick')?.remove();
  }
  if (cfg.icon) pill.insertAdjacentHTML('beforeend', '<span class="tick">selected</span>');
  const holder = pill.closest('[data-qa]');
  if (holder.dataset.qa !== '300000124156941' || document.getElementById('300000150525331-20')
      || pill.textContent.trim() !== 'Yes') return;
  const row = document.getElementById('lastName-34').closest('.input-row').cloneNode(true);
  row.classList.remove('input-row--invalid');
  row.querySelector('.input-row__validation')?.remove();
  const box = row.querySelector('input');
  Object.assign(box, {id: '300000150525331-20', name: '300000150525331', value: ''});
  box.removeAttribute('aria-invalid');
  row.querySelector('label').setAttribute('for', box.id);
  const text = row.querySelector('[id^=labelText-]');
  text.id = 'labelText-' + box.id;
  text.textContent = 'If yes, please provide details.';
  holder.closest('.input-row').after(row);
}, true)"""


def say(field: FormField, value: str) -> Answer:
    return Answer(field_key=field.key, value=value, source="human", confidence=1.0)


async def step_three(page: Page, *, pills: bool = True, icon: bool = False) -> OracleAdapter:
    third = f"{NW_JOB}/apply/section/3"
    await serve_oracle(page, STEP_3, [])
    adapter = oracle(email=EMAIL)
    await adapter.open(page, third)
    if pills:
        await page.evaluate(PILLS_JS, {"icon": icon})
    return adapter


@pytest.mark.browser
async def test_step_three_questions_are_read_as_single_choice_fields(page: Page) -> None:
    adapter = await step_three(page)

    fields = await adapter.fields(page)

    # All 12 of the questions JSON's single-choice questions; their detail boxes aren't drawn.
    assert len(fields) == 12
    assert all(f.kind == "radio" and f.required for f in fields)
    first = fields[0]
    assert first.label == FIRST_QUESTION
    assert first.options == ["Yes", "No"]
    assert first.current_value is None
    # Step 1's Title pills are on the page too, in a section not shown.
    assert "Title" not in {f.label for f in fields}


@pytest.mark.browser
async def test_title_pills_and_sub_form_pills_are_not_offered(page: Page) -> None:
    await serve_oracle(
        page,
        {
            f"{NW_JOB}/apply/section/1": ["lakeview-step1.html"],
            f"{NW_JOB}/apply/section/2": ["lakeview-step2-education-form.html"],
        },
        [],
    )
    adapter = oracle(email=EMAIL)
    await adapter.open(page, f"{NW_JOB}/apply/section/1")
    # Nothing of his says which title he goes by; a guess could be a gendered one.
    fields = await adapter.fields(page)
    assert "Title" not in {f.label for f in fields}
    assert not [f for f in fields if "title" in f.key]

    await adapter.open(page, f"{NW_JOB}/apply/section/2")
    keys = [f.key for f in await adapter.fields(page)]
    assert not [k for k in keys if "educationLevel" in k]


async def work_preferences_step(page: Page, *, required: bool = False) -> OracleAdapter:
    block = (FIXTURES / "fortinet-work-preferences.html").read_text()
    if required:
        at = block.index('for="preferred-locations-')
        start = block.rindex('class="input-row__label"', 0, at)
        marked = 'class="input-row__label input-row__label--required"'
        block = block[:start] + marked + block[start + len('class="input-row__label"') :]
    step = fixture("lakeview-step1.html")
    at = step.index("<apply-flow-block ")
    first = f"{NW_JOB}/apply/section/1"
    await serve(page, step[:at] + block + step[at:], first)
    adapter = oracle(email=EMAIL)
    await adapter.open(page, first)
    return adapter


@pytest.mark.browser
async def test_optional_location_pickers_are_left_empty(page: Page) -> None:
    adapter = await work_preferences_step(page)

    labels = {f.label for f in await adapter.fields(page)}

    # Where he'd like to work, or wouldn't, isn't his home town; Oracle doesn't need either.
    assert not labels & {"Preferred Location", "Excluded Location"}
    assert {"Willing to Relocate", "Last Name"} <= labels


@pytest.mark.browser
async def test_a_required_location_picker_is_still_a_field(page: Page) -> None:
    adapter = await work_preferences_step(page, required=True)

    fields = {f.label: f for f in await adapter.fields(page)}

    assert fields["Preferred Location"].required
    assert "Excluded Location" not in fields


@pytest.mark.browser
async def test_boxes_of_an_add_form_left_open_are_not_read_as_the_steps_own(
    page: Page,
) -> None:
    await serve_oracle(
        page, {f"{NW_JOB}/apply/section/2": ["lakeview-step2-education-form.html"]}, []
    )
    adapter = oracle(email=EMAIL)
    await adapter.open(page, f"{NW_JOB}/apply/section/2")
    assert await page.locator(".profile-item-content--form input[name=major]").count()
    # The captured step has no box of its own outside the Add blocks.
    await page.evaluate(
        """() => document.querySelector('.profile-item-container:has(.profile-item-content--form)')
          .insertAdjacentHTML('beforebegin', '<div class="input-row">'
            + '<label for="nickname">Nickname</label><input id="nickname" type="text"></div>')"""
    )

    fields = await adapter.fields(page)

    inside: list[bool] = await page.evaluate(
        """(keys) => keys.map((key) => {
          try {
            return !!document.querySelector(key)?.closest('.profile-item-content--form');
          } catch (e) { return false; }
        })""",
        [f.key for f in fields],
    )
    assert not any(inside), [f.label for f, i in zip(fields, inside, strict=True) if i]
    assert "Nickname" in {f.label for f in fields}


@pytest.mark.browser
@pytest.mark.parametrize("icon", [False, True])
async def test_a_question_is_answered_by_clicking_its_pill(
    page: Page, tmp_path: Path, icon: bool
) -> None:
    adapter = await step_three(page, icon=icon)
    first = (await adapter.fields(page))[0]

    report = await adapter.fill(
        page, [say(first, "No")], Documents(resume=tmp_path / "r.pdf"), fields=[first]
    )

    assert report.ok, report.mismatches
    assert report.fields[0].actual == "No"
    picked = page.locator(f"{first.key} button[aria-checked=true] .cx-select-pill-name")
    assert [t.strip() for t in await picked.all_inner_texts()] == ["No"]
    assert (await adapter.fields(page))[0].options == ["Yes", "No"]


@pytest.mark.browser
async def test_a_pill_that_does_not_take_the_click_is_not_claimed(
    page: Page, tmp_path: Path
) -> None:
    adapter = await step_three(page, pills=False)
    first = (await adapter.fields(page))[0]

    report = await adapter.fill(
        page, [say(first, "No")], Documents(resume=tmp_path / "r.pdf"), fields=[first]
    )

    [failed] = report.mismatches
    assert failed.field_key == first.key
    assert not failed.ok


@pytest.mark.browser
async def test_questions_left_unpicked_stop_before_the_last_step(
    page: Page, tmp_path: Path
) -> None:
    adapter = await step_three(page)
    fields = await adapter.fields(page)

    await adapter.fill(
        page, [say(fields[0], "No")], Documents(resume=tmp_path / "r.pdf"), fields=fields[:1]
    )
    [blocker] = await adapter.detect_blockers(page)

    assert "Do you have the legal right to work in the U.S.?" in blocker
    assert FIRST_QUESTION not in blocker

    await adapter.fill(
        page,
        [say(f, f.options[-1]) for f in fields[1:]],
        Documents(resume=tmp_path / "r.pdf"),
        fields=fields[1:],
    )
    assert await adapter.detect_blockers(page) == []


@pytest.mark.browser
@pytest.mark.parametrize("required", [True, False])
async def test_a_required_tick_group_left_empty_is_named(
    page: Page, tmp_path: Path, required: bool
) -> None:
    adapter = await step_four(page)
    if required:
        await page.locator("#labelText-US-STANDARD-ORA_ETHNICITY_US_HL-STANDARD-9").evaluate(
            "el => el.closest('label').classList.add('input-row__label--required')"
        )

    await adapter.fill(page, [], Documents(resume=tmp_path / "r.pdf"), fields=[])
    blockers = await adapter.detect_blockers(page)

    assert any("Ethnicity" in b for b in blockers) is required
    await page.locator("label[for=dq-option-4]").click()
    assert not any("Ethnicity" in b for b in await adapter.detect_blockers(page))


# Oracle's check on a link box, played offline on the captured step 4: on leaving it, a link
# without a scheme marks the row invalid with Oracle's message (markup as on step 1's errors).
LINK_CHECK_JS = """() => document.addEventListener('blur', (event) => {
  const box = event.target;
  if (!box.matches?.('input[name^=siteLink-]')) return;
  const row = box.closest('.input-row');
  row.querySelector('.input-row__validation')?.remove();
  const ok = /^https?:\\/\\/[^\\s.]+\\.\\S+$/.test(box.value);
  row.classList.toggle('input-row--invalid', !ok);
  if (!ok) box.closest('.input-row__control-container').insertAdjacentHTML('beforeend',
    '<p class="input-row__validation">Enter the Link 1 in the format: http://example.com.</p>');
}, true)"""


# Oracle's own rule for the boxes behind its drawn ticks (from the real page's stylesheet).
HIDDEN_CONTROL_CSS = (
    ".input-row__hidden-control{width:0;height:0;opacity:0;clip:rect(0, 0, 0, 0);position:absolute}"
)
GENDERS = ["Female", "Male"]
VETERAN_STATUSES = ["Declines to Self-Identify", "Not a Protected Veteran", "Protected Veteran"]
STEP_4_JS = STEP_1_JS | {
    "options": {
        "US-STANDARD-ORA_GENDER-STANDARD": GENDERS,
        "US-STANDARD-ORA_VETERAN_STATUS-STANDARD": VETERAN_STATUSES,
    }
}


async def step_four(page: Page, *, sources: Sequence[str] = (), **kwargs: Any) -> OracleAdapter:
    last = f"{NW_JOB}/apply/section/4"
    await serve_oracle(page, {last: ["lakeview-step4.html"]}, [])
    adapter = oracle(email=EMAIL, settle_ms=1500, **kwargs)
    await adapter.open(page, last)
    await page.evaluate(LINK_CHECK_JS)
    options = STEP_4_JS["options"] | {"sourceName": list(sources)}
    await page.evaluate(CX_JS, STEP_4_JS | {"options": options})
    await page.add_style_tag(content=HIDDEN_CONTROL_CSS)
    return adapter


@pytest.mark.browser
@pytest.mark.parametrize(
    ("answer", "typed"),
    [
        ("linkedin.com/in/example", "https://linkedin.com/in/example"),
        ("http://example.com/me", "http://example.com/me"),
    ],
)
async def test_a_link_gets_the_scheme_oracle_wants(
    page: Page, tmp_path: Path, answer: str, typed: str
) -> None:
    adapter = await step_four(page)
    link = next(f for f in await adapter.fields(page) if f.label == "Link 1")

    report = await adapter.fill(
        page, [say(link, answer)], Documents(resume=tmp_path / "r.pdf"), fields=[link]
    )

    assert report.ok, report.mismatches
    assert await page.locator("input[name=siteLink-1]").input_value() == typed


@pytest.mark.browser
async def test_a_box_oracle_marks_invalid_after_filling_is_a_failure(
    page: Page, tmp_path: Path
) -> None:
    adapter = await step_four(page)
    link = next(f for f in await adapter.fields(page) if f.label == "Link 1")

    report = await adapter.fill(
        page, [say(link, "my portfolio")], Documents(resume=tmp_path / "r.pdf"), fields=[link]
    )

    [failed] = report.mismatches
    assert failed.field_key == link.key
    assert "Enter the Link 1 in the format: http://example.com." in (failed.error or "")


@pytest.mark.browser
async def test_a_pill_row_oracle_still_marks_invalid_is_a_failure(
    page: Page, tmp_path: Path
) -> None:
    adapter = await step_three(page)
    first = (await adapter.fields(page))[0]
    # As on the captured step 4, where Oracle marked each question left empty; here the pick
    # doesn't clear it.
    await page.locator(first.key).evaluate(
        """el => {
          const row = el.closest('.input-row');
          row.classList.add('input-row--invalid');
          row.querySelector('.input-row__control-container').insertAdjacentHTML('beforeend',
            '<p class="input-row__validation">The question field is required.</p>');
        }"""
    )

    report = await adapter.fill(
        page, [say(first, "No")], Documents(resume=tmp_path / "r.pdf"), fields=[first]
    )

    [failed] = report.mismatches
    assert failed.field_key == first.key
    assert "The question field is required." in (failed.error or "")


@pytest.mark.browser
async def test_the_details_box_a_pick_draws_is_read_as_a_new_field(page: Page) -> None:
    adapter = await step_three(page)
    fields = await adapter.fields(page)
    known = {f.key for f in fields}
    assert await adapter.new_fields(page, known) == []

    await page.locator(fields[0].option_keys[0]).click()
    [details] = await adapter.new_fields(page, known)

    assert details.label == "If yes, please provide details."
    assert details.required
    assert details.kind == "text"


@pytest.mark.browser
async def test_a_required_radio_group_left_empty_is_named(page: Page, tmp_path: Path) -> None:
    adapter = await step_four(page)
    # The captured Ethnicity group, made a required radio group.
    await page.locator("#labelText-US-STANDARD-ORA_ETHNICITY_US_HL-STANDARD-9").evaluate(
        """el => {
          const row = el.closest('.input-row');
          row.querySelector('label').classList.add('input-row__label--required');
          for (const box of row.querySelectorAll('input')) box.type = 'radio';
        }"""
    )

    await adapter.fill(page, [], Documents(resume=tmp_path / "r.pdf"), fields=[])

    assert any("Ethnicity" in b for b in await adapter.detect_blockers(page))


@pytest.mark.browser
@pytest.mark.parametrize("earlier_done", [False, True])
async def test_the_last_step_names_what_earlier_steps_left_invalid(
    page: Page, tmp_path: Path, earlier_done: bool
) -> None:
    adapter = await step_four(page)
    if earlier_done:
        await page.evaluate(
            """() => document.querySelectorAll('.input-row--invalid')
              .forEach((row) => row.classList.remove('input-row--invalid'))"""
        )

    await adapter.fill(page, [], Documents(resume=tmp_path / "r.pdf"), fields=[])
    blockers = await adapter.detect_blockers(page)

    # The captured step 4 still has steps 1 and 3 as they were left there: empty.
    named = " ".join(blockers)
    for label in ("First Name", "Address Line 1", FIRST_QUESTION):
        assert (label in named) is not earlier_done
    assert ORACLE_ESIGN in blockers


@pytest.mark.browser
async def test_a_required_box_with_no_label_is_still_named(page: Page, tmp_path: Path) -> None:
    first = f"{NW_JOB}/apply/section/1"
    await serve_oracle(page, STEP_1, [])
    adapter = oracle(email=EMAIL)
    await adapter.open(page, first)
    await page.locator("input[name=lastName]").evaluate(
        """el => {
          el.closest('.input-row').querySelector('label').remove();
          el.removeAttribute('name');
          el.removeAttribute('id');
        }"""
    )

    await adapter.fill(page, [], Documents(resume=tmp_path / "r.pdf"), fields=[])
    [blocker] = await adapter.detect_blockers(page)

    assert "an unlabelled required field" in blocker


# Oracle's upload, played offline on the captured step 4: a file picked into a slot is sent,
# and a moment later the slot drops its input and names the file, the way the real page drew
# the resume slot after an upload (markup from a real run's trace). With `upload` false the
# slot never shows the file, as when Oracle refuses it. The uploading state between wasn't
# captured.
UPLOAD_JS = """(cfg) => document.addEventListener('change', (event) => {
  const input = event.target;
  if (!input.matches('input[name=attachment-upload]') || !cfg.upload) return;
  const name = input.files[0].name;
  const slot = input.closest('.attachment-upload-button');
  // The real page drops the box as soon as the upload starts.
  setTimeout(() => input.closest('.attachment-upload-button__upload-button').remove(), 0);
  setTimeout(() => {
    slot.className = 'attachment-upload-button attachment-upload-button--filled';
    slot.innerHTML = '<div class="attachment-upload-button__container font-family-secondary">'
      + '<div class="attachment-upload-button__filled">'
      + `<button type="button" class="attachment-upload-button__download">${name}</button>`
      + '<button type="button" class="attachment-upload-button__bottom-button">Remove</button>'
      + '</div></div>';
  }, 300);
}, true)"""


def resume_file(tmp_path: Path) -> Path:
    path = tmp_path / "resume.pdf"
    path.write_bytes(b"%PDF-1.4 test")
    return path


@pytest.mark.browser
async def test_his_resume_goes_into_the_resume_slot_and_oracle_shows_it(
    page: Page, tmp_path: Path
) -> None:
    adapter = await step_four(page)
    await page.evaluate(UPLOAD_JS, {"upload": True})
    resume = resume_file(tmp_path)
    slot = next(f for f in await adapter.fields(page) if f.label == "Upload Resume")
    answer = Answer(
        field_key=slot.key, value=FileRef(kind="resume", path=resume), source="resume",
        confidence=1.0,
    )  # fmt: skip

    report = await adapter.fill(page, [answer], Documents(resume=resume), fields=[slot])

    assert report.ok, report.mismatches
    [filled] = report.fields
    assert filled.actual == "resume.pdf"
    assert (
        await page.locator("resume-upload-button .attachment-upload-button__download").inner_text()
        == "resume.pdf"
    )
    # The cover letter slot was left alone.
    assert await page.locator("cover-letter-upload-button input[type=file]").count() == 1


@pytest.mark.browser
async def test_an_upload_oracle_never_shows_is_a_failure(page: Page, tmp_path: Path) -> None:
    adapter = await step_four(page, page_timeout_ms=1000)
    await page.evaluate(UPLOAD_JS, {"upload": False})
    resume = resume_file(tmp_path)
    slot = next(f for f in await adapter.fields(page) if f.label == "Upload Resume")
    answer = Answer(
        field_key=slot.key, value=FileRef(kind="resume", path=resume), source="resume",
        confidence=1.0,
    )  # fmt: skip

    report = await adapter.fill(page, [answer], Documents(resume=resume), fields=[slot])

    [failed] = report.mismatches
    assert failed.field_key == slot.key
    assert report.failed_uploads


async def demographics(adapter: OracleAdapter, page: Page) -> dict[str, FormField]:
    return {
        f.label: f
        for f in await adapter.fields(page)
        if f.section in ("Demographic Information", "Veteran Information")
    }


async def ticked(page: Page) -> list[str]:
    return await page.evaluate(
        "() => [...document.querySelectorAll('[id^=dq-option-]:checked')].map((el) => el.id)"
    )


@pytest.mark.browser
async def test_oracles_tick_boxes_are_read_as_its_two_questions(page: Page) -> None:
    adapter = await step_four(page)

    found = await demographics(adapter, page)

    ethnicity = found["Ethnicity"]
    assert (ethnicity.kind, ethnicity.options) == ("checkbox", ["I am Hispanic or Latino."])
    races = found["Select the races you identify with."]
    assert races.kind == "checkbox"
    assert races.options == [
        "American Indian or Alaska Native",
        "Asian",
        "Black or African American",
        "Native Hawaiian or other Pacific Islander",
        "White",
    ]
    assert races.current_value == []
    assert not [label for label in found if label in races.options]
    assert found["Gender"].options == GENDERS
    assert found["Veteran Status"].options == VETERAN_STATUSES


@pytest.mark.browser
@pytest.mark.parametrize(
    ("eeo", "before", "after"),
    [
        (EEO(hispanic_latino="yes", race="white"), [], ["dq-option-4", "dq-option-1"]),
        (EEO(hispanic_latino="no", race="asian"), ["dq-option-4"], ["dq-option-5"]),
    ],
)
async def test_his_ethnicity_and_race_tick_oracles_boxes(
    page: Page, profile: Profile, eeo: EEO, before: list[str], after: list[str]
) -> None:
    adapter = await step_four(page)
    for box in before:
        await page.locator(f"#{box}").evaluate("el => { el.checked = true; }")
    sharing = profile.model_copy(update={"eeo": eeo})
    fields = list((await demographics(adapter, page)).values())
    ticks = [f for f in fields if f.kind == "checkbox"]

    sheet = await map_answers(ticks, sharing)
    report = await adapter.fill(page, sheet.answers, Documents(), fields=ticks)

    assert sorted(a.field_key for a in sheet.answers) == sorted(f.key for f in ticks)
    assert report.ok, report.mismatches
    assert sorted(await ticked(page)) == sorted(after)


@pytest.mark.browser
async def test_a_race_oracle_does_not_list_ticks_nothing(page: Page, profile: Profile) -> None:
    adapter = await step_four(page)
    sharing = profile.model_copy(update={"eeo": EEO(hispanic_latino="decline", race="two_or_more")})
    ticks = [f for f in (await demographics(adapter, page)).values() if f.kind == "checkbox"]

    sheet = await map_answers(ticks, sharing)
    await adapter.fill(page, sheet.answers, Documents(), fields=ticks)

    assert sheet.answers == []
    assert {u.field_key for u in sheet.unanswered} == {f.key for f in ticks}
    assert await ticked(page) == []


@pytest.mark.browser
async def test_gender_and_veteran_status_are_picked_from_oracles_lists(
    page: Page, profile: Profile, tmp_path: Path
) -> None:
    adapter = await step_four(page)
    sharing = profile.model_copy(update={"eeo": EEO(gender="male", veteran="not_veteran")})
    found = await demographics(adapter, page)
    lists = [found["Gender"], found["Veteran Status"]]

    sheet = await map_answers(lists, sharing)
    report = await adapter.fill(page, sheet.answers, Documents(), fields=lists)

    assert report.ok, report.mismatches
    assert await shown(page, "US-STANDARD-ORA_GENDER-STANDARD") == "Male"
    assert await shown(page, "US-STANDARD-ORA_VETERAN_STATUS-STANDARD") == "Not a Protected Veteran"


def all_done(page: Page) -> Any:
    # As on a form whose earlier steps were filled: the captured one still has them marked.
    return page.evaluate(
        """() => document.querySelectorAll('.input-row--invalid')
          .forEach((row) => row.classList.remove('input-row--invalid'))"""
    )


@pytest.mark.browser
async def test_the_e_signature_is_his_full_name_from_his_profile(
    page: Page, profile: Profile
) -> None:
    adapter = await step_four(page)
    await all_done(page)
    signature = next(f for f in await adapter.fields(page) if f.section == "E-Signature")

    sheet = await map_answers([signature], profile)
    report = await adapter.fill(page, sheet.answers, Documents(), fields=[signature])

    assert report.ok, report.mismatches
    assert sheet.answers[0].source == "profile"
    assert await page.locator("input[name=fullName]").input_value() == profile.full_name
    assert await adapter.detect_blockers(page) == []


@pytest.mark.browser
@pytest.mark.parametrize("source", ["llm", "answer_bank", "default"])
async def test_an_e_signature_not_from_his_profile_is_never_typed(page: Page, source: str) -> None:
    adapter = await step_four(page)
    await all_done(page)
    signature = next(f for f in await adapter.fields(page) if f.section == "E-Signature")
    drafted = Answer(field_key=signature.key, value="Jordan Rivera", source=source, confidence=1)  # type: ignore[arg-type]

    report = await adapter.fill(page, [drafted], Documents(), fields=[signature])

    [failed] = report.mismatches
    assert failed.field_key == signature.key
    assert await page.locator("input[name=fullName]").input_value() == ""
    assert ORACLE_ESIGN in await adapter.detect_blockers(page)


@pytest.mark.browser
async def test_the_last_step_filled_is_ready_and_submit_is_never_clicked(
    page: Page, profile: Profile
) -> None:
    adapter = await step_four(page)
    await all_done(page)
    await page.evaluate(
        """() => document.addEventListener('click', (event) => {
          if (event.target.closest('button.apply-flow-pagination__submit-button'))
            window.submitted = true;
        }, true)"""
    )
    assert await page.locator(adapter.submit_selector or "").count() == 1
    signature = next(f for f in await adapter.fields(page) if f.section == "E-Signature")
    unsigned = await adapter.fill(page, [], Documents(), fields=[])
    assert unsigned.ok
    assert ORACLE_ESIGN in await adapter.detect_blockers(page)

    sheet = await map_answers([signature], profile)
    await adapter.fill(page, sheet.answers, Documents(), fields=[signature])

    assert await adapter.detect_blockers(page) == []
    assert await adapter.next_step(page) is False
    assert await page.evaluate("window.submitted") is None


OPENS_JS = """() => {
  window.opened = [];
  document.addEventListener('click', (event) => {
    const toggle = event.target.closest('button[id$=-toggle-button]');
    if (toggle) window.opened.push(toggle.id.replace(/-\\d+-toggle-button$/, ''));
  }, true);
}"""


@pytest.mark.browser
async def test_oracles_demographic_lists_are_read_once(page: Page, profile: Profile) -> None:
    adapter = await step_four(page)
    await page.evaluate(OPENS_JS)

    fields = await adapter.fields(page)
    gender = next(f for f in fields if f.label == "Gender")
    sharing = profile.model_copy(update={"eeo": EEO(gender="male")})
    sheet = await map_answers([gender], sharing)
    await adapter.fill(page, sheet.answers, Documents(), fields=[gender])
    await adapter.new_fields(page, {f.key for f in fields})
    again = next(f for f in await adapter.fields(page) if f.label == "Gender")

    assert again.options == GENDERS
    # Once each to read it, and Gender once more for the pick.
    assert sorted(await page.evaluate("window.opened")) == sorted(
        [
            "US-STANDARD-ORA_GENDER-STANDARD",
            "US-STANDARD-ORA_VETERAN_STATUS-STANDARD",
            "US-STANDARD-ORA_GENDER-STANDARD",
        ]
    )


@pytest.mark.browser
async def test_a_demographic_list_already_answered_is_not_opened(page: Page) -> None:
    adapter = await step_four(page)
    await page.evaluate(OPENS_JS)
    await page.locator("input[name=US-STANDARD-ORA_GENDER-STANDARD]").fill("Female")

    await adapter.fields(page)

    assert await page.evaluate("window.opened") == ["US-STANDARD-ORA_VETERAN_STATUS-STANDARD"]


@pytest.mark.browser
async def test_a_signature_oracle_marks_invalid_is_named(page: Page, profile: Profile) -> None:
    adapter = await step_four(page)
    await all_done(page)
    signature = next(f for f in await adapter.fields(page) if f.section == "E-Signature")
    sheet = await map_answers([signature], profile)
    await adapter.fill(page, sheet.answers, Documents(), fields=[signature])
    await page.locator("input[name=fullName]").evaluate(
        "el => el.closest('.input-row').classList.add('input-row--invalid')"
    )

    blockers = await adapter.detect_blockers(page)

    assert ORACLE_ESIGN not in blockers
    assert any("Full Name" in b for b in blockers)


@pytest.mark.browser
async def test_a_signature_copied_from_another_form_is_never_typed(page: Page) -> None:
    adapter = await step_four(page)
    signature = next(f for f in await adapter.fields(page) if f.section == "E-Signature")
    copied = Answer(
        field_key=signature.key,
        value="Jordan Rivera",
        source="human",
        confidence=1,
        reused=Reused(wording="Full Name", how="copied", company="Elsewhere"),
    )

    report = await adapter.fill(page, [copied], Documents(), fields=[signature])

    [failed] = report.mismatches
    assert failed.field_key == signature.key
    assert await page.locator("input[name=fullName]").input_value() == ""


@pytest.mark.browser
async def test_ticks_outside_the_demographic_blocks_are_not_grouped(page: Page) -> None:
    adapter = await step_four(page)
    await page.evaluate(
        """() => document.querySelector('.apply-flow-block--diversity')
          .classList.remove('apply-flow-block--diversity')"""
    )

    labels = {f.label for f in await adapter.fields(page)}

    assert "Ethnicity" not in labels
    assert "Asian" in labels


# Step 4's Source Name block, played by step 2's Add sub-form mock with its captured sub-form.
# The tile's number is Lakeview's own; Teky finds the block by its title.
SOURCE_TILE = "add300013536835084-4"
SOURCES = ["Company Website", "Employee Referral", "LinkedIn", "Newspaper"]


async def source_step(page: Page, sources: Sequence[str] = SOURCES, **cfg: Any) -> OracleAdapter:
    adapter = await step_four(page, sources=sources)
    form = (FIXTURES / "lakeview-step4-source-form.html").read_text()
    await page.evaluate(
        STEP_2_JS, {"forms": {SOURCE_TILE: form}, "options": {"sourceName": sources}, **cfg}
    )
    return adapter


async def fill_source(
    adapter: OracleAdapter, page: Page, profile: Profile, label: str = "Source Name"
) -> tuple[list[FormField], FillReport]:
    assert await adapter.add_entries(page, {}) == []
    fields = [f for f in await adapter.fields(page) if f.label == label]
    sheet = await map_answers(fields, profile)
    return fields, await adapter.fill(page, sheet.answers, Documents(), fields=fields)


def saved_sources(page: Page) -> Any:
    return page.locator(
        f"[data-qa={SOURCE_TILE.replace('add', 'profileItem')}]"
        ":not(.apply-flow-profile-item-tile--active)"
    ).count()


@pytest.mark.browser
async def test_source_name_is_picked_from_oracles_list_and_saved(
    page: Page, profile: Profile
) -> None:
    adapter = await source_step(page)

    [source], report = await fill_source(adapter, page, profile)

    assert source.options == SOURCES
    assert report.ok, report.mismatches
    assert await page.evaluate("window.saved") == [{"source": "LinkedIn"}]
    assert await no_open_sub_form(page)
    assert await saved_sources(page) == 1
    assert await page.evaluate("window.cancelled") == 0


@pytest.mark.browser
async def test_a_source_saved_on_an_earlier_visit_is_left_alone(
    page: Page, profile: Profile
) -> None:
    adapter = await source_step(page, cards=[[SOURCE_TILE, ["Newspaper"]]])

    [source], report = await fill_source(adapter, page, profile)

    assert source.current_value == ["Newspaper"]
    assert report.ok, report.mismatches
    assert await page.evaluate("window.saved") == []
    assert await saved_sources(page) == 1
    assert await no_open_sub_form(page)


@pytest.mark.browser
async def test_a_source_draft_oracle_still_marks_invalid_is_reported_not_left(
    page: Page, profile: Profile
) -> None:
    adapter = await source_step(page, cards=[[SOURCE_TILE, ["Newspaper"], True]])

    _, report = await fill_source(adapter, page, profile)

    [failed] = report.mismatches
    assert failed.label == "Source Name"
    assert "own browser" in (failed.error or "")
    assert await page.evaluate("window.saved") == []
    assert await no_open_sub_form(page)


@pytest.mark.browser
async def test_a_source_teky_has_no_answer_for_is_cancelled_and_reported(
    page: Page, profile: Profile
) -> None:
    adapter = await source_step(page, sources=["Newspaper", "Radio"])

    [source], report = await fill_source(adapter, page, profile)

    [failed] = report.mismatches
    assert failed.label == "Source Name"
    assert failed.field_key == source.key
    assert "add it in your own browser" in (failed.error or "")
    assert await page.evaluate("window.saved") == []
    assert await page.evaluate("window.cancelled") == 1
    assert await no_open_sub_form(page)


@pytest.mark.browser
async def test_a_source_oracle_will_not_save_is_cancelled_and_reported(
    page: Page, profile: Profile
) -> None:
    adapter = await source_step(page, refuse=[SOURCE_TILE])

    _, report = await fill_source(adapter, page, profile)

    [failed] = report.mismatches
    assert failed.label == "Source Name"
    assert "Oracle kept its form open" in (failed.error or "")
    assert "add it in your own browser" in (failed.error or "")
    assert await page.evaluate("window.cancelled") == 1
    assert await no_open_sub_form(page)
    assert await saved_sources(page) == 0
    # Reported once, not again on the step's next batch.
    again = await adapter.fill(page, [], Documents(), fields=[])
    assert again.mismatches == []


@pytest.mark.browser
async def test_a_source_form_the_fill_never_reached_is_cancelled_and_reported(
    page: Page,
) -> None:
    adapter = await source_step(page)
    assert await adapter.add_entries(page, {}) == []

    report = await adapter.fill(page, [], Documents(), fields=[])

    assert [f.label for f in report.mismatches] == ["Source Name"]
    assert await page.evaluate("window.cancelled") == 1
    assert await no_open_sub_form(page)


@pytest.mark.browser
async def test_a_source_the_llm_guessed_is_never_saved(page: Page, profile: Profile) -> None:
    adapter = await source_step(page, sources=["Newspaper", "Radio"])
    assert await adapter.add_entries(page, {}) == []
    [source] = [f for f in await adapter.fields(page) if f.label == "Source Name"]
    guess = DraftAnswer(field_key=source.key, value="Newspaper", confidence=0.9, rationale="")
    llm = FakeLLM({"DraftAnswers": [DraftAnswers(answers=[guess])]})
    sheet = await map_answers([source], profile, llm=llm)
    assert [a.source for a in sheet.answers] == ["llm"]

    report = await adapter.fill(page, sheet.answers, Documents(), fields=[source])

    [failed] = report.mismatches
    assert failed.label == "Source Name"
    assert "own browser" in (failed.error or "")
    assert await page.evaluate("window.saved") == []
    assert await page.evaluate("window.cancelled") == 1
    assert await no_open_sub_form(page)


@pytest.mark.browser
async def test_approve_takes_the_source_he_added_after_teky_refused_a_guess(
    page: Page, profile: Profile, tmp_path: Path
) -> None:
    adapter = await source_step(page, sources=["Newspaper", "Radio"])
    await all_done(page)
    fields, sheet, _ = await prepare_step_four(adapter, page, profile, tmp_path)
    [source] = [f for f in fields if f.label == "Source Name"]
    guess = Answer(field_key=source.key, value="Newspaper", source="llm", confidence=0.9)
    sheet = sheet.model_copy(update={"answers": [*sheet.answers, guess]})

    # He adds his own in his browser; the refused guess must not be held against it.
    await page.locator(f"[data-qa={SOURCE_TILE}]").click()
    await page.locator("input[name=sourceName]").fill("Radio")
    await page.locator(".save-btn").click()
    await page.wait_for_function("() => window.saved.length === 1")

    after = await _refill(
        oracle(email=EMAIL, settle_ms=1500), page, fields, sheet, Documents(resume_file(tmp_path))
    )
    assert not [p for p in after if "Source Name" in p], after


@pytest.mark.browser
async def test_a_source_oracle_does_not_list_is_cancelled_and_reported(page: Page) -> None:
    adapter = await source_step(page)
    assert await adapter.add_entries(page, {}) == []
    [source] = [f for f in await adapter.fields(page) if f.label == "Source Name"]
    saved = Answer(field_key=source.key, value="Billboard", source="answer_bank", confidence=1)

    report = await adapter.fill(page, [saved], Documents(), fields=[source])

    [failed] = report.mismatches
    assert failed.label == "Source Name"
    assert "Billboard" in (failed.error or "")
    assert await page.evaluate("window.saved") == []
    assert await page.evaluate("window.cancelled") == 1
    assert await no_open_sub_form(page)


@pytest.mark.browser
async def test_a_source_form_that_never_opens_is_reported(page: Page) -> None:
    adapter = await source_step(page)
    await page.locator(f"[data-qa={SOURCE_TILE}]").evaluate(
        "(tile) => tile.closest('.profile-add-item').classList.add('profile-add-item--disabled')"
    )
    assert await adapter.add_entries(page, {}) == []
    [source] = [f for f in await adapter.fields(page) if f.label == "Source Name"]
    saved = Answer(field_key=source.key, value="LinkedIn", source="answer_bank", confidence=1)

    report = await adapter.fill(page, [saved], Documents(), fields=[source])

    [failed] = report.mismatches
    assert "didn't open" in (failed.error or "")
    assert await page.evaluate("window.saved") == []


@pytest.mark.browser
async def test_a_source_form_that_opens_late_is_still_saved(page: Page, profile: Profile) -> None:
    adapter = await source_step(page, openAfter=2500)

    _, report = await fill_source(adapter, page, profile)

    assert report.ok, report.mismatches
    assert await page.evaluate("window.saved") == [{"source": "LinkedIn"}]
    assert await no_open_sub_form(page)


@pytest.mark.browser
async def test_a_where_heard_block_is_found_by_its_question(page: Page, profile: Profile) -> None:
    adapter = await source_step(page)
    await page.evaluate(
        """() => {
          const block = document.querySelector('[id=block-300013536835084]');
          block.querySelector('.apply-flow-block__title span').textContent =
            'How did you hear about us?';
        }"""
    )

    [source], report = await fill_source(adapter, page, profile, "How did you hear about us?")

    assert source.options == SOURCES
    assert report.ok, report.mismatches
    assert len(await page.evaluate("window.saved")) == 1


async def prepare_step_four(
    adapter: OracleAdapter, page: Page, profile: Profile, tmp_path: Path
) -> tuple[list[FormField], AnswerSheet, FillReport]:
    assert await adapter.add_entries(page, {}) == []
    fields = await adapter.fields(page)
    documents = Documents(resume=resume_file(tmp_path))
    sheet = await map_answers(fields, profile, documents=documents)
    return fields, sheet, await adapter.fill(page, sheet.answers, documents, fields=fields)


@pytest.mark.browser
async def test_the_whole_last_step_fills_with_source_name_and_approves(
    page: Page, profile: Profile, tmp_path: Path
) -> None:
    adapter = await source_step(page)
    await page.evaluate(UPLOAD_JS, {"upload": True})
    await all_done(page)

    fields, sheet, report = await prepare_step_four(adapter, page, profile, tmp_path)

    by_label = {f.label: f for f in report.fields}
    assert by_label["Source Name"].ok
    assert by_label["Upload Resume"].ok
    assert await page.evaluate("window.saved") == [{"source": "LinkedIn"}]
    assert await no_open_sub_form(page)
    assert ORACLE_ESIGN not in await adapter.detect_blockers(page)

    # Approve fills the reviewed answers again on the same draft, the source already saved.
    problems = await _refill(
        oracle(email=EMAIL, settle_ms=1500), page, fields, sheet, Documents(resume_file(tmp_path))
    )

    assert not [p for p in problems if "Source Name" in p], problems
    assert await page.evaluate("window.saved") == [{"source": "LinkedIn"}]


@pytest.mark.browser
async def test_approve_after_a_reported_source_needs_it_added_then_takes_his(
    page: Page, profile: Profile, tmp_path: Path
) -> None:
    adapter = await source_step(page, sources=["Newspaper", "Radio"])
    await all_done(page)
    fields, sheet, report = await prepare_step_four(adapter, page, profile, tmp_path)
    assert [f.label for f in report.mismatches if f.label == "Source Name"] == ["Source Name"]

    before = await _refill(
        oracle(email=EMAIL, settle_ms=1500), page, fields, sheet, Documents(resume_file(tmp_path))
    )
    assert [p for p in before if "Source Name" in p]
    assert await no_open_sub_form(page)

    # He adds it himself in his own browser.
    await page.locator(f"[data-qa={SOURCE_TILE}]").click()
    await page.locator("input[name=sourceName]").fill("Radio")
    await page.locator(".save-btn").click()
    await page.wait_for_function("() => window.saved.length === 1")

    after = await _refill(
        oracle(email=EMAIL, settle_ms=1500), page, fields, sheet, Documents(resume_file(tmp_path))
    )
    assert not [p for p in after if "Source Name" in p], after
