import os
from collections.abc import AsyncIterator, Iterator

import pytest
from playwright.async_api import Browser, Page, async_playwright
from playwright.async_api import Error as PlaywrightError

from teky.apply import form
from teky.apply.browser import launch_browser, new_context
from teky.apply.profile import Profile, load_profile
from teky.resume.models import MasterResume, load_master
from tests.apply.mock_ats import CAPTURES, LOCAL, MockATS
from tests.resume.canned import EXPERIENCED, FIXTURES, MASTER


@pytest.fixture(scope="session")
def profile() -> Profile:
    return load_profile(FIXTURES / "profile.yaml")


@pytest.fixture(scope="session")
def master() -> MasterResume:
    return load_master(MASTER)


@pytest.fixture(scope="session")
def experienced_profile() -> Profile:
    return load_profile(EXPERIENCED / "profile.yaml")


@pytest.fixture(scope="session")
def experienced_master() -> MasterResume:
    return load_master(EXPERIENCED / "master.yaml")


@pytest.fixture(autouse=True)
def public_dns() -> None:
    """Real lookups here, as Chromium made them before its traffic went through each context's
    proxy. The shared stand-in gives every name one public address that never answers, so a
    page would wait out every connection to it."""


@pytest.fixture(autouse=True)
def quick_menus(monkeypatch: pytest.MonkeyPatch) -> None:
    # The mock's lists are drawn at once, and every dropdown read paid a full real-site poll:
    # about a third of each Workday wizard test.
    monkeypatch.setattr(form, "SETTLE_POLL_S", 0.05)
    monkeypatch.setattr(form, "_CLOSE_MS", 300)


@pytest.fixture(scope="session")
def ats_server() -> Iterator[MockATS]:
    server = MockATS()
    server.start()
    yield server
    server.stop()


@pytest.fixture
def ats(ats_server: MockATS) -> MockATS:
    ats_server.submissions.clear()
    ats_server.workday.reset()
    ats_server.captures = CAPTURES
    return ats_server


@pytest.fixture(scope="session")
async def browser() -> AsyncIterator[Browser]:
    async with async_playwright() as playwright:
        try:
            browser = await launch_browser(playwright)
        except PlaywrightError as exc:
            # CI sets this so a broken browser install fails loudly instead of skipping.
            if os.environ.get("TEKY_REQUIRE_BROWSER"):
                raise
            pytest.skip(f"chromium can't launch here: {str(exc).splitlines()[0]}")
        yield browser
        await browser.close()


@pytest.fixture
async def page(browser: Browser) -> AsyncIterator[Page]:
    context = await new_context(browser, allowed_hosts=LOCAL)
    page = await context.new_page()
    page.set_default_timeout(5000)
    yield page
    await context.close()
