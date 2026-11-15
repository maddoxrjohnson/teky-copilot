import asyncio
from pathlib import Path

import pytest
from playwright.async_api import Page, Route

from teky.apply.adapters import POSTING_CLOSED, IcimsAdapter, adapter_for
from teky.apply.adapters.icims import ICIMS_SIGN_IN
from tests.fakes import no_pause

ICIMS = Path(__file__).parents[1] / "fixtures" / "ats" / "icims"
HOST = "https://careers-cayuseholdings.icims.com"
JOB = f"{HOST}/jobs/4790/servicenow-lead%2c-business-analyst/job"
# The one function of iCIMS's own script the outer page needs to draw its job frame.
ONLOAD_STUB = "window.icimsAddOnload = (draw) => window.addEventListener('load', draw);"
# The frame's first document, which reloads it with its size in the URL as iCIMS's does.
RESIZING = (
    "<html><body><script>location.replace(location.href + '&width=1264')</script></body></html>"
)
CLOSED = "<html><body><p>This job is no longer accepting applications.</p></body></html>"


def fixture(name: str) -> str:
    return (ICIMS / name).read_text()


def past_apply(requested: list[str]) -> list[str]:
    return [url for url in requested if "mode=apply" in url or "/login" in url]


async def icims_site(
    page: Page, *, frame: str | None = None, frame_delay_s: float = 0, job_status: int = 200
) -> list[str]:
    requested: list[str] = []
    page.on("request", lambda request: requested.append(request.url))
    await page.route("**/*", lambda route: route.abort())

    async def serve(route: Route) -> None:
        url = route.request.url
        if url.endswith("/script/common/icims.js"):
            await route.fulfill(content_type="text/javascript", body=ONLOAD_STUB)
        elif url == JOB:
            body = fixture("cayuse-job.html") if job_status == 200 else "gone"
            await route.fulfill(status=job_status, content_type="text/html", body=body)
        elif url.startswith(f"{JOB}?in_iframe=1"):
            await asyncio.sleep(frame_delay_s)
            body = frame or fixture("cayuse-job-iframe.html")
            if frame_delay_s and "width=" not in url:
                body = RESIZING
            await route.fulfill(content_type="text/html", body=body)
        else:
            await route.abort()

    await page.route(lambda url: "icims.com" in url, serve)
    return requested


@pytest.mark.parametrize(
    "url",
    [
        JOB,
        "https://jobs-childrensmercykc.icims.com/jobs/39715/sr-data-engineer/job?in_iframe=1",
    ],
)
def test_icims_job_pages_get_the_icims_adapter(url: str) -> None:
    assert adapter_for(url).name == "icims"


def test_a_host_that_only_mentions_icims_is_not_icims() -> None:
    assert adapter_for("https://icims.com.example.org/jobs/1/job").name == "generic"


@pytest.mark.browser
async def test_the_framed_job_page_stops_for_a_person_without_clicking_apply(page: Page) -> None:
    requested = await icims_site(page)
    adapter = IcimsAdapter(pace=no_pause)

    await adapter.open(page, JOB)

    assert page.frame(name="icims_content_iframe") is not None
    assert await adapter.detect_blockers(page) == [ICIMS_SIGN_IN]
    assert await adapter.fields(page) == []
    assert not past_apply(requested)


@pytest.mark.parametrize(
    "url",
    [
        f"{JOB}?in_iframe=1",
        f"{JOB}?mode=job&in_iframe=1&iis=Indeed",
        # Saved after Apply was clicked: the frame writes its own address into the window's.
        f"{JOB}?mode=apply&apply=yes&in_iframe=1&hashed=-1834356743",
        f"{JOB}?mode=apply&apply=yes&hashed=-1834356743",
        JOB,
    ],
)
def test_any_link_to_a_job_opens_the_job_page_itself(url: str) -> None:
    assert IcimsAdapter().application_url(url) == JOB


@pytest.mark.browser
async def test_a_link_to_the_bare_job_frame_still_stops_for_a_person(page: Page) -> None:
    # Opened at the top, the frame's own script sends the window to the page around it.
    await icims_site(page)
    adapter = IcimsAdapter(pace=no_pause)

    await adapter.open(page, f"{JOB}?in_iframe=1")

    assert page.url == JOB
    assert page.frame(name="icims_content_iframe") is not None
    assert await adapter.detect_blockers(page) == [ICIMS_SIGN_IN]


@pytest.mark.browser
@pytest.mark.parametrize(
    "url",
    [
        f"{HOST}/jobs/4790/servicenow-lead%2c-business-analyst/login",
        f"{HOST}/jobs/login?loginOnly=1",
        f"{HOST}/jobs/search?ss=1",
    ],
)
async def test_a_link_that_is_not_a_job_page_is_never_opened(page: Page, url: str) -> None:
    requested = await icims_site(page)
    adapter = IcimsAdapter(pace=no_pause)

    await adapter.open(page, url)

    assert requested == []
    assert await adapter.detect_blockers(page) == [ICIMS_SIGN_IN]


@pytest.mark.browser
async def test_a_closed_job_in_the_frame_says_so(page: Page) -> None:
    await icims_site(page, frame=CLOSED)
    adapter = IcimsAdapter(pace=no_pause)

    await adapter.open(page, JOB)

    assert await adapter.detect_blockers(page) == [POSTING_CLOSED]


@pytest.mark.browser
async def test_a_frame_that_loads_late_and_reloads_is_read_once_settled(page: Page) -> None:
    await icims_site(page, frame=CLOSED, frame_delay_s=0.5)
    adapter = IcimsAdapter(pace=no_pause)

    await adapter.open(page, JOB)

    assert await adapter.detect_blockers(page) == [POSTING_CLOSED]


@pytest.mark.browser
@pytest.mark.parametrize("status", [404, 410])
async def test_a_job_page_that_is_gone_is_closed(page: Page, status: int) -> None:
    await icims_site(page, job_status=status)
    adapter = IcimsAdapter(pace=no_pause)

    await adapter.open(page, JOB)

    assert await adapter.detect_blockers(page) == [POSTING_CLOSED]


@pytest.mark.browser
async def test_submit_never_clicks_on_icims(page: Page) -> None:
    requested = await icims_site(page)
    adapter = IcimsAdapter(pace=no_pause)
    await adapter.open(page, JOB)

    result = await adapter.submit(page)

    assert not result.clicked
    assert not result.confirmed
    assert result.blocker == ICIMS_SIGN_IN
    assert not past_apply(requested)
