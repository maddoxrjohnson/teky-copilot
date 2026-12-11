import json
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
from playwright.async_api import Page, Route

from teky.apply.adapters import adapter_for
from teky.apply.adapters.base import FillError, StepError
from teky.apply.adapters.oracle import (
    ORACLE_CAPTCHA,
    ORACLE_EMAIL_GATE,
    ORACLE_ESIGN,
    ORACLE_GATE_ERROR,
    ORACLE_REFUSED,
    ORACLE_TERMS,
    OracleAdapter,
)
from teky.apply.sheet import AnswerSheet, Documents
from teky.services.applying.filling import _open
from teky.services.applying.refilling import _refill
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
# gives the terms box's drawn tick its size.
ORACLE_JS = """<style>
.apply-flow-input-checkbox__button {display: inline-block; width: 1em; height: 1em}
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
    if (!response.ok) return;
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

    async def code(tenant: str, since: datetime, *, reset: bool = False) -> str | None:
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

    async def no_code(tenant: str, since: datetime, *, reset: bool = False) -> str | None:
        return None

    adapter = oracle(email=EMAIL)

    assert await _open(adapter, page, NW_GATE, no_code) is None

    assert len(posted) == 1
    assert await page.locator("#pin-code-1").count() == 1
    assert await adapter.detect_blockers(page) == [
        f"Oracle emailed a code to {EMAIL}; finish this one in your own browser"
    ]
    assert await adapter.fields(page) == []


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


@pytest.mark.browser
async def test_the_e_signature_is_left_unsigned_on_the_last_step(page: Page) -> None:
    last = f"{NW_JOB}/apply/section/4"
    await serve_oracle(page, {last: ["lakeview-step4.html"]}, [])
    adapter = oracle(email=EMAIL)
    await adapter.open(page, last)

    keys = [f.key for f in await adapter.fields(page)]

    assert keys
    assert not [k for k in keys if "fullName" in k]
    assert await adapter.next_step(page) is False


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
    last = f"{NW_JOB}/apply/section/4"
    await serve_oracle(page, {last: ["lakeview-step4.html"]}, [])
    adapter = oracle(email=EMAIL)
    await adapter.open(page, last)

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
