import asyncio
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import parse_qs, quote, urlsplit

import pytest
from playwright.async_api import Page, Route

from teky.apply.adapters import POSTING_CLOSED, TaleoAdapter, adapter_for
from teky.apply.adapters.taleo import (
    TALEO_UNKNOWN_START,
    taleo_account,
    taleo_known,
    taleo_made,
    taleo_not_made,
    taleo_unclear,
    taleo_unknown,
    taleo_unknown_boxes,
)
from teky.apply.adapters.workday import Login
from teky.domain.enums import AtsProvider
from tests.fakes import no_pause

TALEO = Path(__file__).parents[1] / "fixtures" / "ats" / "taleo" / "apply"
HOST = "https://textron.taleo.net"
JOB = f"{HOST}/careersection/textron/jobdetail.ftl?job=342688&lang=en"
JOBAPPLY = f"{HOST}/careersection/textron/jobapply.ftl?job=342688&lang=en"
LOGIN = f"{HOST}/careersection/iam/accessmanagement/login.jsf"
REGISTER = f"{HOST}/careersection/iam/accessmanagement/register.jsf"
SIGN_IN_BOX = "#dialogTemplate-dialogForm-login-name1"
USER_NAME_BOX = "#dialogTemplate-dialogForm-userName"
# The email is the test persona's.
EMAIL = "jordan.rivera@example.com"
PASSWORD = "Aa1!Bb2@Cc3#Dd4$Ee5%Ff6^"
# Taleo's own script isn't captured: a stub stands in for cmdSubmit, which fills in the command
# and submits the form. The error page's shape and what secureSubmit does are unverified until
# the first live registration (capture 2b).
CORE_JS_STUB = """
window.taleo = {core: {event: {setAndReturnFalse: (e) => false}}};
function cmdSubmit(formId, cmdId) {
  document.getElementById("jsfCmdId").value = cmdId;
  document.getElementById(formId).submit();
}
"""
FLOW_PAGE = "<html><body><h1>Your Job Application</h1><p>Personal information</p></body></html>"
# How an employer's own page links to a section: only the sign-in, the real address encoded.
SEARCH = "https://texashealth.taleo.net/careersection/ex3/jobsearch.ftl"
SIGN_IN_LINK = (
    "https://texashealth.taleo.net/careersection/iam/accessmanagement/login.jsf"
    f"?redirectionURI={quote(SEARCH, safe='')}"
)
ENCODED_JOBAPPLY = quote(JOBAPPLY, safe="")


def fixture(name: str) -> str:
    return (TALEO / name).read_text()


class FakeAccounts:
    """The Accounts calls the Taleo adapter makes, kept in memory."""

    def __init__(self, *, known: bool = False) -> None:
        self.known = known
        self.logins: list[tuple[str, AtsProvider]] = []
        self.used_tenants: list[str] = []

    async def login(self, tenant: str, *, provider: AtsProvider = AtsProvider.WORKDAY) -> Login:
        self.logins.append((tenant, provider))
        return Login(
            tenant=tenant,
            email=EMAIL,
            password=PASSWORD,
            known=self.known,
            created_at=datetime.now(UTC),
        )

    async def used(self, tenant: str) -> None:
        self.used_tenants.append(tenant)


def register_page(extra: str = "") -> str:
    return fixture("textron-register.html").replace("</body>", f"{extra}</body>")


def refused_page(words: str) -> str:
    return register_page(f'<div id="errorIAM" tabindex="-1">{words}</div>')


async def taleo_site(
    page: Page,
    *,
    jobapply_body: str | None = None,
    jobapply_status: int = 200,
    create_body: str | None = None,
    register_body: str | None = None,
    registered: list[str] | None = None,
) -> list[tuple[str, str]]:
    """`create_body` is the page the Create a New Account button leads to, `register_body` what
    register.jsf answers (nothing, when unset); `registered` collects the bodies posted to it."""
    requested: list[tuple[str, str]] = []
    page.on("request", lambda request: requested.append((request.method, request.url)))
    await page.route("**/*", lambda route: route.abort())

    async def serve(route: Route) -> None:
        url = route.request.url
        if url == JOBAPPLY:
            body = jobapply_body or fixture("textron-jobapply-redirect.html")
            await route.fulfill(status=jobapply_status, content_type="text/html", body=body)
        elif url.startswith(LOGIN):
            posted = route.request.method == "POST"
            body = (create_body or register_page()) if posted else fixture("textron-login.html")
            await route.fulfill(content_type="text/html", body=body)
        elif url.startswith(REGISTER) and register_body is not None:
            if registered is not None:
                registered.append(route.request.post_data or "")
            await route.fulfill(content_type="text/html", body=register_body)
        elif url.endswith("/akira/pub/js/akira-corec.js"):
            await route.fulfill(content_type="text/javascript", body=CORE_JS_STUB)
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


def posts(requested: list[tuple[str, str]], url: str) -> list[str]:
    return [u for method, u in requested if method == "POST" and u.startswith(url)]


@pytest.mark.browser
async def test_a_new_taleo_account_is_registered_with_the_email_as_user_name(page: Page) -> None:
    registered: list[str] = []
    requested = await taleo_site(page, register_body=FLOW_PAGE, registered=registered)
    accounts = FakeAccounts()
    paces: list[int] = []

    async def pace() -> None:
        paces.append(1)

    adapter = TaleoAdapter(pace=pace, accounts=accounts)

    await adapter.open(page, JOB)

    assert accounts.logins == [("textron.taleo.net", AtsProvider.TALEO)]
    assert len(posts(requested, LOGIN)) == 1
    assert len(posts(requested, REGISTER)) == 1
    sent = parse_qs(registered[0])
    prefix = "dialogTemplate-dialogForm-"
    assert sent[prefix + "userName"] == [EMAIL]
    assert sent[prefix + "password"] == [PASSWORD]
    assert sent[prefix + "passwordConfirm"] == [PASSWORD]
    assert sent[prefix + "email"] == [EMAIL]
    assert sent[prefix + "emailConfirm"] == [EMAIL]
    assert sent["jsfCmdId"] == [prefix + "defaultCmd"]
    assert len(paces) == 5
    assert accounts.used_tenants == ["textron.taleo.net"]
    blockers = await adapter.detect_blockers(page)
    assert blockers == [taleo_made("textron.taleo.net", EMAIL)]
    assert PASSWORD not in blockers[0]


@pytest.mark.browser
async def test_taleo_refusing_the_registration_stops_with_its_own_words(page: Page) -> None:
    requested = await taleo_site(
        page, register_body=refused_page("This user name is already used.")
    )
    accounts = FakeAccounts()
    adapter = TaleoAdapter(pace=no_pause, accounts=accounts)

    await adapter.open(page, JOB)

    assert len(posts(requested, REGISTER)) == 1
    assert accounts.used_tenants == []
    blockers = await adapter.detect_blockers(page)
    assert blockers == [taleo_not_made("textron.taleo.net", "This user name is already used.")]
    assert PASSWORD not in blockers[0]


@pytest.mark.browser
@pytest.mark.parametrize("submit_delay_ms", [260, 449, 517, 777])
async def test_a_slow_refusal_page_is_never_read_as_a_made_account(
    page: Page, submit_delay_ms: int
) -> None:
    # Register submits a moment after the click, and the refusal's head holds its body back:
    # between the two the page has neither the user name nor the sign-in box.
    requested = await taleo_site(
        page,
        register_body=refused_page("This user name is already used.").replace(
            "<head>", '<head><script src="/slow-head.js"></script>', 1
        ),
    )
    late_submit = CORE_JS_STUB.replace(
        "document.getElementById(formId).submit();",
        f"setTimeout(() => document.getElementById(formId).submit(), {submit_delay_ms});",
    )

    async def slow_head(route: Route) -> None:
        await asyncio.sleep(1.5)
        await route.fulfill(content_type="text/javascript", body="")

    await page.route(
        "**/akira/pub/js/akira-corec.js",
        lambda route: route.fulfill(content_type="text/javascript", body=late_submit),
    )
    await page.route("**/slow-head.js", slow_head)
    accounts = FakeAccounts()
    adapter = TaleoAdapter(pace=no_pause, accounts=accounts)

    await adapter.open(page, JOB)

    assert len(posts(requested, REGISTER)) == 1
    assert accounts.used_tenants == []
    assert await adapter.detect_blockers(page) == [
        taleo_not_made("textron.taleo.net", "This user name is already used.")
    ]


@pytest.mark.browser
# Unset, the register post never answers; register_page() shows the form again without words.
@pytest.mark.parametrize("register_body", [None, register_page()], ids=["no answer", "form again"])
async def test_taleo_saying_nothing_about_the_registration_is_an_honest_unknown(
    page: Page, monkeypatch: pytest.MonkeyPatch, register_body: str | None
) -> None:
    await taleo_site(page, register_body=register_body)
    accounts = FakeAccounts()
    adapter = TaleoAdapter(pace=no_pause, accounts=accounts)
    monkeypatch.setattr(adapter, "form_timeout_ms", 1500)

    await adapter.open(page, JOB)

    assert accounts.used_tenants == []
    assert await adapter.detect_blockers(page) == [taleo_unclear("textron.taleo.net")]


@pytest.mark.browser
@pytest.mark.parametrize(
    "extra",
    [
        '<input type="text" id="extra" name="extra">',
        '<select id="extra"><option>What was your first pet?</option></select>',
        '<input type="checkbox" id="extra">',
        '<div class="g-recaptcha" style="width:300px;height:80px">challenge</div>',
    ],
)
async def test_an_unknown_box_on_taleo_registration_stops_before_typing(
    page: Page, extra: str
) -> None:
    registered: list[str] = []
    requested = await taleo_site(
        page, create_body=register_page(extra), register_body=FLOW_PAGE, registered=registered
    )
    accounts = FakeAccounts()
    adapter = TaleoAdapter(pace=no_pause, accounts=accounts)

    await adapter.open(page, JOB)

    assert posts(requested, REGISTER) == []
    assert registered == []
    for box in ("userName", "password", "passwordConfirm", "email", "emailConfirm"):
        assert await page.locator(f"#dialogTemplate-dialogForm-{box}").input_value() == ""
    assert accounts.used_tenants == []
    blockers = await adapter.detect_blockers(page)
    if "recaptcha" in extra:
        assert blockers == ["recaptcha challenge"]
    else:
        assert blockers == [taleo_unknown_boxes("textron.taleo.net")]


@pytest.mark.browser
async def test_a_known_taleo_account_is_not_registered_again(page: Page) -> None:
    requested = await taleo_site(page, register_body=FLOW_PAGE)
    accounts = FakeAccounts(known=True)
    adapter = TaleoAdapter(pace=no_pause, accounts=accounts)

    await adapter.open(page, JOB)

    assert [method for method, _ in requested if method == "POST"] == []
    assert await page.locator(USER_NAME_BOX).count() == 0
    assert accounts.used_tenants == []
    assert await adapter.detect_blockers(page) == [taleo_known("textron.taleo.net", EMAIL)]


def test_only_taleo_accounts_reach_the_taleo_adapter() -> None:
    kept = FakeAccounts()

    workday_only = adapter_for(JOB, pace=no_pause, accounts=kept)
    taleo = adapter_for(JOB, pace=no_pause, taleo_accounts=kept)

    assert isinstance(workday_only, TaleoAdapter)
    assert workday_only.accounts is None
    assert isinstance(taleo, TaleoAdapter)
    assert taleo.accounts is kept


@pytest.mark.browser
async def test_taleo_without_accounts_still_stops_at_sign_in(page: Page) -> None:
    requested = await taleo_site(page, register_body=FLOW_PAGE)
    adapter = TaleoAdapter(pace=no_pause)

    await adapter.open(page, JOB)

    assert await page.locator(SIGN_IN_BOX).count() == 1
    assert [method for method, _ in requested if method == "POST"] == []
    assert await adapter.detect_blockers(page) == [taleo_account("textron.taleo.net")]
