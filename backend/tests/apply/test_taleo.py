from pathlib import Path
from urllib.parse import quote, urlsplit

import pytest
from playwright.async_api import Page, Route

from teky.apply.adapters import POSTING_CLOSED, TaleoAdapter, adapter_for
from teky.apply.adapters.taleo import TALEO_UNKNOWN_START, taleo_account, taleo_unknown
from tests.fakes import no_pause

TALEO = Path(__file__).parents[1] / "fixtures" / "ats" / "taleo" / "apply"
HOST = "https://textron.taleo.net"
JOB = f"{HOST}/careersection/textron/jobdetail.ftl?job=342688&lang=en"
JOBAPPLY = f"{HOST}/careersection/textron/jobapply.ftl?job=342688&lang=en"
LOGIN = f"{HOST}/careersection/iam/accessmanagement/login.jsf"
# How an employer's own page links to a section: only the sign-in, the real address encoded.
SEARCH = "https://texashealth.taleo.net/careersection/ex3/jobsearch.ftl"
SIGN_IN_LINK = (
    "https://texashealth.taleo.net/careersection/iam/accessmanagement/login.jsf"
    f"?redirectionURI={quote(SEARCH, safe='')}"
)
ENCODED_JOBAPPLY = quote(JOBAPPLY, safe="")


def fixture(name: str) -> str:
    return (TALEO / name).read_text()


async def taleo_site(
    page: Page, *, jobapply_body: str | None = None, jobapply_status: int = 200
) -> list[tuple[str, str]]:
    requested: list[tuple[str, str]] = []
    page.on("request", lambda request: requested.append((request.method, request.url)))
    await page.route("**/*", lambda route: route.abort())

    async def serve(route: Route) -> None:
        url = route.request.url
        if url == JOBAPPLY:
            body = jobapply_body or fixture("textron-jobapply-redirect.html")
            await route.fulfill(status=jobapply_status, content_type="text/html", body=body)
        elif url.startswith(LOGIN):
            await route.fulfill(content_type="text/html", body=fixture("textron-login.html"))
        else:
            await route.abort()

    await page.route(lambda url: url.startswith(HOST), serve)
    return requested


def urls(requested: list[tuple[str, str]]) -> list[str]:
    return [url for _, url in requested]


@pytest.mark.browser
async def test_the_apply_page_stops_at_taleo_sign_in_and_names_the_host(page: Page) -> None:
    requested = await taleo_site(page)
    adapter = TaleoAdapter(pace=no_pause)

    await adapter.open(page, JOB)

    assert "/iam/accessmanagement/login.jsf" in page.url
    blockers = await adapter.detect_blockers(page)
    assert blockers == [taleo_account("textron.taleo.net")]
    assert blockers[0].startswith("Taleo needs an account at textron.taleo.net")
    assert await adapter.fields(page) == []
    sent = urls(requested)
    login = next(i for i, url in enumerate(sent) if url.startswith(LOGIN))
    assert sent.index(JOBAPPLY) < login
    assert not [method for method, _ in requested if method == "POST"]


@pytest.mark.parametrize(
    "url",
    [
        JOB,
        JOBAPPLY,
        SIGN_IN_LINK,
        SEARCH,
    ],
)
def test_taleo_career_section_urls_get_the_taleo_adapter(url: str) -> None:
    assert adapter_for(url).name == "taleo"


@pytest.mark.parametrize(
    "url",
    [
        "https://zone.tbe.taleo.net/careersection/x/jobdetail.ftl?job=1",
        "https://www.taleo.net/careersection/x/jobdetail.ftl?job=1",
        "https://texashealth.taleo.net/",
        "https://texashealth.taleo.net/smartorg/iam/accessmanagement/login.jsf",
        "https://taleo.net.example.org/careersection/x/jobdetail.ftl?job=1",
        "https://a.b.taleo.net/careersection/x/jobdetail.ftl?job=1",
    ],
)
def test_hosts_that_are_not_a_taleo_career_section_are_not_taleo(url: str) -> None:
    assert adapter_for(url).name != "taleo"


@pytest.mark.parametrize(
    ("url", "opened"),
    [
        (JOB, JOBAPPLY),
        (JOBAPPLY, JOBAPPLY),
        (
            f"{HOST}/careersection/textron/jobdetail.ftl?lang=fr&job=342688#top",
            JOBAPPLY,
        ),
        (
            f"{LOGIN}?lang=en&redirectionURI={ENCODED_JOBAPPLY}&TARGET={ENCODED_JOBAPPLY}",
            JOBAPPLY,
        ),
        (
            "https://texashealth.taleo.net/careersection/iam/accessmanagement/login.jsf"
            "?redirectionURI="
            + quote(
                "https://texashealth.taleo.net/careersection/ex3/jobdetail.ftl?job=77", safe=""
            ),
            "https://texashealth.taleo.net/careersection/ex3/jobapply.ftl?job=77&lang=en",
        ),
        (
            f"{HOST}/careersection/textron/jobdetail.ftl?job=REQ-12.3_a",
            f"{HOST}/careersection/textron/jobapply.ftl?job=REQ-12.3_a&lang=en",
        ),
    ],
)
def test_any_link_to_a_job_opens_its_jobapply_page(url: str, opened: str) -> None:
    assert TaleoAdapter().application_url(url) == opened


@pytest.mark.browser
@pytest.mark.parametrize(
    "url",
    [
        SIGN_IN_LINK,
        f"{HOST}/careersection/textron/jobsearch.ftl",
        f"{HOST}/careersection/iam/accessmanagement/login.jsf?redirectionURI=x",
        f"{LOGIN}?redirectionURI="
        + quote("https://other.taleo.net/careersection/ex/jobapply.ftl?job=1", safe=""),
    ],
)
async def test_a_link_without_a_job_number_is_never_opened(page: Page, url: str) -> None:
    requested = await taleo_site(page)
    adapter = TaleoAdapter(pace=no_pause)

    assert adapter.application_url(url) == url
    await adapter.open(page, url)

    assert requested == []
    blockers = await adapter.detect_blockers(page)
    assert blockers == [taleo_unknown(urlsplit(url).hostname or "")]


@pytest.mark.browser
async def test_an_apply_page_without_the_sign_in_is_an_honest_unknown_stop(
    page: Page, monkeypatch: pytest.MonkeyPatch
) -> None:
    await taleo_site(page, jobapply_body="<html><body><p>Privacy notice</p></body></html>")
    adapter = TaleoAdapter(pace=no_pause)
    monkeypatch.setattr(adapter, "form_timeout_ms", 500)

    await adapter.open(page, JOB)

    blockers = await adapter.detect_blockers(page)
    assert len(blockers) == 1
    assert blockers[0].startswith(TALEO_UNKNOWN_START)
    assert "textron.taleo.net" in blockers[0]
    assert blockers != [taleo_account("textron.taleo.net")]


@pytest.mark.browser
async def test_a_gone_apply_page_is_closed(page: Page) -> None:
    await taleo_site(page, jobapply_body="gone", jobapply_status=404)
    adapter = TaleoAdapter(pace=no_pause)

    await adapter.open(page, JOB)

    assert await adapter.detect_blockers(page) == [POSTING_CLOSED]


@pytest.mark.browser
async def test_submit_never_clicks_on_taleo(page: Page) -> None:
    requested = await taleo_site(page)
    adapter = TaleoAdapter(pace=no_pause)
    await adapter.open(page, JOB)

    result = await adapter.submit(page)

    assert not result.clicked
    assert not result.confirmed
    assert result.blocker == taleo_account("textron.taleo.net")
    assert not [method for method, _ in requested if method == "POST"]
