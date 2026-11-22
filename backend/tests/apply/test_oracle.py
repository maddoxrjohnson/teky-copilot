from pathlib import Path

import pytest
from playwright.async_api import Page

from teky.apply.adapters import adapter_for
from teky.apply.adapters.oracle import ORACLE_EMAIL_GATE, OracleAdapter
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
