import asyncio
import contextlib
import struct
import uuid
from pathlib import Path
from typing import cast

import pytest
from playwright.async_api import Browser, BrowserContext, FilePayload, Page, Request
from playwright.async_api import Error as PlaywrightError
from structlog.testing import capture_logs

from teky.apply import browser as browser_module
from teky.apply.answers import DraftAnswer, DraftAnswers, map_answers
from teky.apply.browser import (
    _TRACES,
    PRIVATE_REDIRECT,
    UNCHECKED_REDIRECT,
    ApplySession,
    PrivateRedirect,
    PrivateRedirects,
    _Guard,
    _Trace,
    application_session,
    hide_window,
    new_context,
    private_redirect_in,
    redirect_stop,
    resolver_rules,
    show_window,
)
from teky.apply.escalation import PageSignals, Reason, decide, read_signals
from teky.apply.form import extract_fields
from teky.apply.profile import Profile
from teky.apply.sheet import Documents, JobContext
from teky.http import BLOCKED_DOMAINS, BLOCKED_IN_ANY_COUNTRY
from teky.llm.fake import FakeLLM
from teky.resume.models import MasterResume
from tests.apply.mock_ats import LOCAL, MockATS

pytestmark = pytest.mark.browser

PDF = FilePayload(name="resume.pdf", mimeType="application/pdf", buffer=b"%PDF-1.4 mock resume")


@pytest.mark.parametrize(
    "url",
    [
        "https://www.linkedin.com/jobs/view/123",
        "https://app.joinhandshake.com/jobs/1",
        "https://hiring.cafe/",
        "https://www.indeed.com/viewjob?jk=abc",
        "https://uk.indeed.co.uk/",
    ],
)
async def test_the_browser_refuses_blocked_platforms(page: Page, url: str) -> None:
    with pytest.raises(PlaywrightError, match="ERR_BLOCKED_BY_CLIENT"):
        await page.goto(url)


@pytest.mark.parametrize(
    "target", ["http://www.linkedin.com:65534/", "http://ca.indeed.com:65534/"]
)
async def test_redirects_to_blocked_platforms_dead_end(
    browser: Browser, ats: MockATS, target: str
) -> None:
    # Routes never see a redirect hop, so the host resolver rules have to stop it. Every other
    # host goes to a closed local port, so without the rule this fails differently, DNS or not.
    rules = f"{resolver_rules()}, MAP * 127.0.0.1"
    ruled = await browser.browser_type.launch(args=[f"--host-resolver-rules={rules}"])
    try:
        page = await (await new_context(ruled, allowed_hosts=LOCAL)).new_page()
        with pytest.raises(PlaywrightError, match="ERR_CONNECTION_REFUSED"):
            await page.goto(ats.url("redirect?to=http://unblocked.example:65534/"))
        await page.wait_for_url(lambda u: u.startswith("chrome-error:"))
        with pytest.raises(PlaywrightError, match="ERR_NAME_NOT_RESOLVED"):
            await page.goto(ats.url(f"redirect?to={target}"))
    finally:
        await ruled.close()


async def test_a_private_redirect_stops_a_session_that_ends_normally(
    browser: Browser, ats: MockATS, tmp_path: Path
) -> None:
    # Routes never see a redirect hop, so the request event is what catches it. The port is
    # closed so this doesn't depend on 127.0.0.2 being reachable on the machine.
    pages: list[Page] = []

    async def run() -> None:
        async with application_session(
            browser, tmp_path, uuid.uuid4(), trace=False, allowed_hosts=LOCAL
        ) as session:
            pages.append(session.page)
            with contextlib.suppress(PlaywrightError):
                await session.page.goto(ats.url("redirect?to=http://127.0.0.2:65534/"))

    with capture_logs() as logs, pytest.raises(PrivateRedirect, match=PRIVATE_REDIRECT) as exc:
        await run()
    assert exc.value.__cause__ is None
    assert pages[0].is_closed()
    hits = [entry for entry in logs if entry["event"] == "apply.private_request"]
    assert [entry["host"] for entry in hits] == ["127.0.0.2"]


async def test_a_private_redirect_still_stops_the_session_when_the_trace_fails_to_save(
    browser: Browser, ats: MockATS, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pages: list[Page] = []

    async def broken(self: object) -> None:
        raise RuntimeError("trace not saved")

    monkeypatch.setattr(_Trace, "pause", broken)

    async def run() -> None:
        async with application_session(
            browser, tmp_path, uuid.uuid4(), trace=True, allowed_hosts=LOCAL
        ) as session:
            pages.append(session.page)
            with contextlib.suppress(PlaywrightError):
                await session.page.goto(ats.url("redirect?to=http://127.0.0.2:65534/"))

    with pytest.raises(PrivateRedirect, match=PRIVATE_REDIRECT):
        await run()
    assert pages[0].is_closed()


async def test_a_private_redirect_still_stops_the_session_when_closing_the_context_fails(
    browser: Browser, ats: MockATS, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_close = BrowserContext.close

    async def close_then_fail(self: BrowserContext, **kwargs: object) -> None:
        await real_close(self)
        raise RuntimeError("close failed")

    monkeypatch.setattr(BrowserContext, "close", close_then_fail)

    async def run() -> None:
        async with application_session(
            browser, tmp_path, uuid.uuid4(), trace=False, allowed_hosts=LOCAL
        ) as session:
            with contextlib.suppress(PlaywrightError):
                await session.page.goto(ats.url("redirect?to=http://127.0.0.2:65534/"))

    with pytest.raises(PrivateRedirect, match=PRIVATE_REDIRECT):
        await run()


async def test_a_private_redirect_stops_a_session_whose_page_closed_under_it(
    browser: Browser, ats: MockATS, tmp_path: Path
) -> None:
    async def run() -> None:
        async with application_session(
            browser, tmp_path, uuid.uuid4(), trace=False, allowed_hosts=LOCAL
        ) as session:
            # Waiting starts before the goto, so the guard can't close the page first.
            async with session.page.expect_event("close", timeout=5000):
                with contextlib.suppress(PlaywrightError):
                    await session.page.goto(ats.url("redirect?to=http://127.0.0.2:65534/"))
            await session.page.title()

    with pytest.raises(PrivateRedirect, match=PRIVATE_REDIRECT) as exc:
        await run()
    assert isinstance(exc.value.__cause__, PlaywrightError)


@pytest.mark.parametrize("how", ["body", "settle"])
async def test_a_cancel_after_a_private_redirect_still_carries_the_stop(
    how: str, browser: Browser, ats: MockATS, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if how == "settle":

        async def cancelled(self: object) -> bool:
            raise asyncio.CancelledError()

        monkeypatch.setattr(PrivateRedirects, "settle", cancelled)

    async def run() -> None:
        # The guard records the host before it closes the page, so the hop is on record.
        async with (
            application_session(
                browser, tmp_path, uuid.uuid4(), trace=False, allowed_hosts=LOCAL
            ) as session,
            session.page.expect_event("close", timeout=5000),
        ):
            with contextlib.suppress(PlaywrightError):
                await session.page.goto(ats.url("redirect?to=http://127.0.0.2:65534/"))
            if how == "body":
                raise asyncio.CancelledError()

    with pytest.raises(asyncio.CancelledError) as exc:
        await run()
    assert private_redirect_in(exc.value)


async def test_a_cancel_during_a_slow_redirect_check_still_carries_the_stop(
    browser: Browser, ats: MockATS, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    checking = asyncio.Event()
    body_done = asyncio.Event()
    release = asyncio.Event()
    is_public = _Guard._is_public

    async def slow(self: _Guard, host: str, port: int) -> bool:
        if host == "127.0.0.2":
            # A hostname hop's lookup, held until the test has sent the cancel.
            checking.set()
            await release.wait()
        return await is_public(self, host, port)

    monkeypatch.setattr(_Guard, "_is_public", slow)

    async def run() -> None:
        async with application_session(
            browser, tmp_path, uuid.uuid4(), trace=False, allowed_hosts=LOCAL
        ) as session:
            with contextlib.suppress(PlaywrightError):
                await session.page.goto(ats.url("redirect?to=http://127.0.0.2:65534/"))
            body_done.set()

    task = asyncio.create_task(run())
    await asyncio.wait_for(asyncio.gather(checking.wait(), body_done.wait()), 5)
    # The body has returned, so this lands in the settle that waits for the check.
    task.cancel()
    await asyncio.sleep(0.1)
    release.set()
    with pytest.raises(asyncio.CancelledError) as exc:
        await task
    assert private_redirect_in(exc.value)


async def test_a_redirect_check_that_fails_stops_the_session_as_unchecked(
    browser: Browser, ats: MockATS, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    is_public = _Guard._is_public
    pages: list[Page] = []

    async def broken(self: _Guard, host: str, port: int) -> bool:
        if host == "127.0.0.2":
            raise RuntimeError("lookup broke")
        return await is_public(self, host, port)

    monkeypatch.setattr(_Guard, "_is_public", broken)

    async def run() -> None:
        async with application_session(
            browser, tmp_path, uuid.uuid4(), trace=False, allowed_hosts=LOCAL
        ) as session:
            pages.append(session.page)
            async with session.page.expect_event("close", timeout=5000):
                with contextlib.suppress(PlaywrightError):
                    await session.page.goto(ats.url("redirect?to=http://127.0.0.2:65534/"))

    with capture_logs() as logs, pytest.raises(PrivateRedirect) as exc:
        await run()

    assert str(exc.value) == UNCHECKED_REDIRECT
    assert exc.value.unchecked
    assert pages[0].is_closed()
    failed = [e for e in logs if e["event"] == "apply.redirect_check_failed"]
    assert len(failed) == 1
    assert failed[0]["host"] == "127.0.0.2"
    assert failed[0]["exc_info"]


def test_a_real_private_hop_beats_an_unchecked_one() -> None:
    redirects = PrivateRedirects()
    redirects.unchecked.append("unknown.example")
    assert redirects.stop().unchecked
    redirects.hosts.append("127.0.0.2")
    stop = redirects.stop()
    assert str(stop) == PRIVATE_REDIRECT
    assert stop.hosts == ["127.0.0.2"]
    assert not stop.unchecked


async def test_a_cancel_with_only_an_unchecked_hop_carries_the_unchecked_stop() -> None:
    private = PrivateRedirects()
    private.unchecked.append("hop.example")

    with pytest.raises(asyncio.CancelledError) as exc:
        async with browser_module._stop_on_private(private):
            raise asyncio.CancelledError()

    cause = exc.value.__cause__
    assert isinstance(cause, PrivateRedirect)
    assert cause.unchecked
    assert str(cause) == UNCHECKED_REDIRECT
    assert private.stopped


async def test_a_redirect_check_that_breaks_outside_the_lookup_is_recorded_as_unchecked() -> None:
    class Guard:
        async def redirect(
            self, context: BrowserContext, request: Request, redirects: PrivateRedirects
        ) -> None:
            raise RuntimeError("closing pages broke")

    class Hop:
        url = "http://Hop.Example./x"
        redirected_from = object()

    private = PrivateRedirects()
    with capture_logs() as logs:
        private.watch(cast(_Guard, Guard()), cast(BrowserContext, object()), cast(Request, Hop()))
        assert await private.settle()

    assert private.unchecked == ["hop.example"]
    assert private.hosts == []
    failed = [e for e in logs if e["event"] == "apply.redirect_check_failed"]
    assert len(failed) == 1
    assert failed[0]["host"] == "hop.example"
    assert failed[0]["exc_info"]


async def test_a_real_private_hop_upgrades_an_already_chained_unchecked_stop() -> None:
    private = PrivateRedirects()
    private.hosts.append("127.0.0.2")

    async def body() -> None:
        async with browser_module._stop_on_private(private):
            try:
                raise PrivateRedirect(["hop.example"], unchecked=True)
            except PrivateRedirect:
                raise asyncio.CancelledError() from None

    with pytest.raises(asyncio.CancelledError) as exc:
        await body()

    stop = redirect_stop(exc.value)
    assert stop is not None
    assert not stop.unchecked
    assert stop.hosts == ["127.0.0.2"]


async def test_a_cancel_with_a_redirect_check_still_unresolved_logs_the_host(
    browser: Browser, ats: MockATS, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(browser_module, "_CANCEL_SETTLE_S", 0.1)
    checking = asyncio.Event()
    body_done = asyncio.Event()
    release = asyncio.Event()
    is_public = _Guard._is_public

    async def slow(self: _Guard, host: str, port: int) -> bool:
        if host == "127.0.0.2":
            checking.set()
            await release.wait()
        return await is_public(self, host, port)

    monkeypatch.setattr(_Guard, "_is_public", slow)

    async def run() -> None:
        async with application_session(
            browser, tmp_path, uuid.uuid4(), trace=False, allowed_hosts=LOCAL
        ) as session:
            with contextlib.suppress(PlaywrightError):
                await session.page.goto(ats.url("redirect?to=http://127.0.0.2:65534/"))
            body_done.set()

    task = asyncio.create_task(run())
    try:
        await asyncio.wait_for(asyncio.gather(checking.wait(), body_done.wait()), 5)
        with capture_logs() as logs:
            task.cancel()
            with pytest.raises(asyncio.CancelledError) as exc:
                await task
    finally:
        release.set()

    assert not private_redirect_in(exc.value)
    unresolved = [e for e in logs if e["event"] == "apply.redirect_check_unresolved"]
    assert len(unresolved) == 1
    assert unresolved[0]["hosts"] == ["127.0.0.2"]


async def test_a_private_redirect_in_a_popup_closes_every_page_and_stops_the_session(
    browser: Browser, ats: MockATS, tmp_path: Path
) -> None:
    pages: list[Page] = []

    async def run() -> None:
        async with application_session(
            browser, tmp_path, uuid.uuid4(), trace=False, allowed_hosts=LOCAL
        ) as session:
            pages.append(session.page)
            await session.page.goto(ats.url("greenhouse"))
            async with session.page.expect_popup() as opened:
                await session.page.evaluate("window.open('about:blank')")
            popup = await opened.value
            pages.append(popup)
            async with session.page.expect_event("close", timeout=5000):
                with contextlib.suppress(PlaywrightError):
                    await popup.goto(ats.url("redirect?to=http://127.0.0.2:65534/"))

    with pytest.raises(PrivateRedirect, match=PRIVATE_REDIRECT):
        await run()
    assert len(pages) == 2
    assert all(page.is_closed() for page in pages)


async def test_a_redirect_to_a_localhost_name_stops_the_session(
    browser: Browser, ats: MockATS, tmp_path: Path
) -> None:
    # The system resolver may not know *.localhost, but Chromium sends it to loopback itself.
    async def run() -> None:
        async with application_session(
            browser, tmp_path, uuid.uuid4(), trace=False, allowed_hosts=LOCAL
        ) as session:
            with contextlib.suppress(PlaywrightError):
                await session.page.goto(ats.url("redirect?to=http://teky.localhost:65534/"))
            await session.page.wait_for_event("close", timeout=5000)

    with pytest.raises(PrivateRedirect, match=PRIVATE_REDIRECT):
        await run()


async def test_a_private_redirect_from_an_iframe_closes_every_page(
    browser: Browser, ats: MockATS, tmp_path: Path
) -> None:
    # Every page, not just the iframe's, so a run in another window stops too.
    closed: list[bool] = []

    async def run() -> None:
        async with application_session(
            browser, tmp_path, uuid.uuid4(), trace=False, allowed_hosts=LOCAL
        ) as session:
            other = await session.page.context.new_page()
            hop = ats.url("redirect?to=http://127.0.0.2:65534/")
            with contextlib.suppress(PlaywrightError):
                await session.page.set_content(f'<iframe src="{hop}"></iframe>')
            with contextlib.suppress(PlaywrightError):
                await other.wait_for_event("close", timeout=5000)
            closed.append(other.is_closed())

    with pytest.raises(PrivateRedirect, match=PRIVATE_REDIRECT):
        await run()
    assert closed == [True]


async def test_a_redirect_to_an_allowed_host_keeps_the_session(
    browser: Browser, ats: MockATS, tmp_path: Path
) -> None:
    async with application_session(
        browser, tmp_path, uuid.uuid4(), trace=False, allowed_hosts=LOCAL
    ) as session:
        await session.page.goto(ats.url(f"redirect?to={ats.url('confirmation')}"))
        assert session.page.url == ats.url("confirmation")
        assert not session.page.is_closed()


async def test_subresources_on_blocked_platforms_are_dropped(page: Page, ats: MockATS) -> None:
    failed: list[str] = []
    page.on("requestfailed", lambda request: failed.append(request.url))
    await page.goto(ats.url("confirmation"))
    await page.evaluate(
        """() => new Promise((resolve) => {
            const img = new Image();
            img.onerror = img.onload = resolve;
            img.src = "https://px.ads.linkedin.com/collect?pid=1";
        })"""
    )
    assert failed == ["https://px.ads.linkedin.com/collect?pid=1"]


async def test_a_context_refuses_private_addresses_it_was_not_told_about(
    browser: Browser, ats: MockATS
) -> None:
    context = await new_context(browser)
    try:
        with pytest.raises(PlaywrightError, match="ERR_ADDRESS_UNREACHABLE"):
            await (await context.new_page()).goto(ats.url("confirmation"))
    finally:
        await context.close()


async def test_a_prepared_form_is_captured_at_twice_its_css_size(
    browser: Browser, tmp_path: Path
) -> None:
    # Sharp enough to read small labels when the review page zooms in on it.
    context = await new_context(browser)
    try:
        page = await context.new_page()
        await page.set_content('<body style="margin:0"><div style="height:3000px"></div></body>')
        shot = await ApplySession(context, page, tmp_path).screenshot("prepared")
    finally:
        await context.close()
    width, height = struct.unpack(">II", shot.read_bytes()[16:24])
    assert (width, height) == (2560, 6000)


async def test_a_page_cannot_reach_other_private_hosts(page: Page, ats: MockATS) -> None:
    # The dashboard API, a router, cloud metadata: all private, none on the allowlist.
    failed: list[str] = []
    page.on("requestfailed", lambda request: failed.append(request.url))
    await page.goto(ats.url("confirmation"))
    await page.evaluate(
        """() => Promise.allSettled(
            ["http://127.0.0.2:8000/api/ingest/run", "http://169.254.169.254/latest/"]
                .map((url) => fetch(url, { method: "POST", mode: "no-cors" })),
        )"""
    )
    assert sorted(failed) == [
        "http://127.0.0.2:8000/api/ingest/run",
        "http://169.254.169.254/latest/",
    ]


def test_resolver_rules_cover_every_blocked_domain() -> None:
    rules = resolver_rules().split(", ")
    for domain in BLOCKED_DOMAINS:
        assert f"MAP {domain} ~NOTFOUND" in rules
        assert f"MAP *.{domain} ~NOTFOUND" in rules
    for brand in BLOCKED_IN_ANY_COUNTRY:
        assert f"MAP {brand}.* ~NOTFOUND" in rules
        assert f"MAP *.{brand}.* ~NOTFOUND" in rules


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("greenhouse", PageSignals()),
        ("lever", PageSignals()),
        ("greenhouse_captcha", PageSignals(captcha="recaptcha")),
        ("login_wall", PageSignals(login_wall=True)),
        ("confirmation", PageSignals(confirmation=True)),
    ],
)
async def test_page_signals(page: Page, ats: MockATS, name: str, expected: PageSignals) -> None:
    await page.goto(ats.url(name))
    assert await read_signals(page) == expected


@pytest.mark.parametrize(
    ("html", "captcha"),
    [
        (
            '<div class="h-captcha" data-sitekey="x"><iframe src="/hcaptcha"></iframe></div>',
            "hcaptcha",
        ),
        ('<div class="cf-turnstile" data-sitekey="x"></div>', "turnstile"),
        # Lever renders its hCaptcha invisible from script, so only the hidden iframes say so.
        (
            '<div class="h-captcha" data-sitekey="x">'
            '<iframe src="/hcaptcha" style="position: fixed; visibility: hidden"></iframe></div>',
            None,
        ),
        (
            '<iframe title="reCAPTCHA" src="/recaptcha/api2/anchor?k=x&size=invisible"></iframe>',
            None,
        ),
        ('<div class="g-recaptcha" data-size="invisible"></div>', None),
        ('<div class="g-recaptcha" style="display: none"></div>', None),
        # Cloudflare's hidden response input on a real form is an invisible Turnstile.
        ('<input type="hidden" name="cf-turnstile-response">', None),
    ],
)
async def test_only_solvable_captchas_count(page: Page, html: str, captcha: str | None) -> None:
    await page.set_content(f"<form><input name=q><textarea></textarea>{html}</form>")
    assert (await read_signals(page)).captcha == captcha


async def test_greenhouse_posts_what_was_filled(page: Page, ats: MockATS) -> None:
    await page.goto(ats.url("greenhouse"))
    await page.fill("#first_name", "Jordan")
    await page.fill("#email", "jordan.rivera@example.com")
    await page.click("#question_32541503")
    await page.click("[role=option]:text-is('Yes')")
    await page.fill("#candidate-location", "Colum")
    await page.press("#candidate-location", "ArrowDown")
    await page.click("[role=option]:text-is('Columbus, Ohio, United States')")
    await page.check("#question_32541508_1")
    await page.check("#question_32541508_3")
    await page.set_input_files("#resume", files=[PDF])
    await page.click("button[type=submit]")
    await page.wait_for_url("**/confirmation?board=greenhouse")

    assert await read_signals(page) == PageSignals(confirmation=True)
    posted = ats.last("greenhouse")
    assert posted.value("first_name") == "Jordan"
    assert posted.value("email") == "jordan.rivera@example.com"
    assert posted.value("question_32541503") == "Yes"
    assert posted.value("candidate-location") == "Columbus, Ohio, United States"
    assert posted.fields["question_32541508[]"] == ["1101", "1103"]
    assert posted.value("gender") == ""
    assert posted.files["resume"].filename == "resume.pdf"
    assert posted.files["resume"].data == PDF["buffer"]
    assert "cover_letter" not in posted.files


async def test_lever_posts_what_was_filled(page: Page, ats: MockATS) -> None:
    card = "cards[8f1e2d3c-0000-4000-8000-00000000c4d5]"
    await page.goto(ats.url("lever"))
    await page.fill('input[name="name"]', "Jordan Rivera")
    await page.fill('input[name="urls[GitHub]"]', "https://github.com/jordan-rivera-example")
    await page.check(f'input[name="{card}[field0]"][value="Yes"]')
    await page.check(f'input[name="{card}[field1]"][value="Python"]')
    await page.select_option('select[name="eeo[gender]"]', "Decline to self-identify")
    await page.set_input_files("#resume-upload-input", files=[PDF])
    await page.click("#btn-submit")
    await page.wait_for_url("**/confirmation?board=lever")

    posted = ats.last("lever")
    assert posted.value("name") == "Jordan Rivera"
    assert posted.value("urls[GitHub]") == "https://github.com/jordan-rivera-example"
    assert posted.value(f"{card}[field0]") == "Yes"
    assert posted.fields[f"{card}[field1]"] == ["Python"]
    assert posted.value("eeo[gender]") == "Decline to self-identify"
    assert posted.value("eeo[race]") == ""
    assert posted.files["resume"].content_type == "application/pdf"


async def test_ashby_posts_what_was_filled(page: Page, ats: MockATS) -> None:
    await page.goto(ats.url("ashby"))
    await page.fill("#_systemfield_name", "Jordan Rivera")
    await page.click("._yesno_hkyf8_143 >> nth=0 >> text=Yes")
    await page.click("._yesno_hkyf8_143 >> nth=1 >> text=No")
    await page.check("text=Developer Experience")
    await page.check("#privacy-consent")
    await page.set_input_files("#_systemfield_resume", files=[PDF])
    await page.click("text=Submit Application")
    await page.wait_for_url("**/confirmation?board=ashby")

    posted = ats.last("ashby")
    assert posted.value("_systemfield_name") == "Jordan Rivera"
    assert posted.value("2b3c4d5e-2222-4c2e-9e8f-5d6a7b8c9d03") == "Yes"
    assert posted.value("3c4d5e6f-3333-4c2e-9e8f-5d6a7b8c9d04") == "No"
    assert posted.value("5e6f7081-5555-4c2e-9e8f-5d6a7b8c9d06") == "Developer Experience"
    assert posted.value("privacy_consent") == "yes"
    assert posted.files["_systemfield_resume"].filename == "resume.pdf"


async def test_greenhouse_from_page_to_verdict(
    page: Page, ats: MockATS, profile: Profile, master: MasterResume
) -> None:
    await page.goto(ats.url("greenhouse"))
    fields = await extract_fields(page)
    keys = {f.label: f.key for f in fields}
    llm = FakeLLM()
    llm.add(
        DraftAnswers,
        lambda call: DraftAnswers(
            answers=[
                DraftAnswer(
                    field_key=keys[
                        "How many years of professional experience do you have with Kubernetes?"
                    ],
                    value="needs_human",
                    confidence=0.0,
                    rationale="the resume shows a Helm migration, not years of Kubernetes",
                ),
                DraftAnswer(
                    field_key=keys["Why do you want to work at Acme Robotics?"],
                    value="I want to build the platform robots ship on.",
                    confidence=0.9,
                    rationale="drafted from the posting",
                ),
                DraftAnswer(
                    field_key=keys["Which offices could you work from?"],
                    value=["Remote (US)"],
                    confidence=0.8,
                    rationale="the profile is in Ohio and open to relocating",
                ),
            ]
        ),
    )

    sheet = await map_answers(
        fields,
        profile,
        master=master,
        documents=Documents(resume=ats.root / "confirmation.html"),
        job=JobContext(
            title="Software Engineer, Platform", company="Acme Robotics", description=""
        ),
        llm=llm,
        model="smart",
    )
    verdict = decide(fields, sheet, min_confidence=0.75)

    answered = {a.field_key: a.value for a in sheet.answers}
    assert answered["#country"] == "United States +1"
    assert answered["#candidate-location"] == "Columbus, OH"
    assert answered["#question_32541504"] == "No"
    assert answered["#gender"] == "Decline To Self Identify"
    assert answered["#veteran_status"] == "I am not a protected veteran"
    assert answered["#question_32541505"] == "Company careers page"
    assert "#cover_letter" not in answered
    assert [(r.reason, r.field_key) for r in verdict.reasons] == [
        (Reason.REQUIRED_UNANSWERED, "#question_32541506"),
        (Reason.LOW_CONFIDENCE, "#question_32541507"),
    ]


@pytest.mark.browser
async def test_a_window_is_given_the_whole_screen(browser: Browser) -> None:
    context = await new_context(browser, shown=True)
    page = await context.new_page()
    try:
        await show_window(page)
        cdp = await context.new_cdp_session(page)
        bounds = (await cdp.send("Browser.getWindowForTarget"))["bounds"]
        screen = await page.evaluate("[screen.availWidth, screen.availHeight]")
        assert bounds["windowState"] == "maximized"
        assert [bounds["width"], bounds["height"]] == screen
    finally:
        await context.close()


@pytest.mark.browser
async def test_a_window_filled_out_of_sight_is_parked_not_minimized(
    browser: Browser, tmp_path: Path
) -> None:
    # Chrome stops drawing a minimized window, and Eightfold's menus then lose picks. The page
    # opens behind the user's windows instead, so it never has their keyboard.
    async with application_session(browser, tmp_path, "app", trace=False, shown=True) as session:
        page = session.page
        assert session.context.pages == [page]
        await hide_window(page)
        cdp = await session.context.new_cdp_session(page)
        bounds = (await cdp.send("Browser.getWindowForTarget"))["bounds"]
        assert (bounds["left"], bounds["windowState"]) == (-10000, "normal")
        await page.set_content("<input id=a><button id=b onclick='window.hit=1'>b</button>")
        await page.fill("#a", "typed")
        await page.click("#b")
        assert await page.evaluate("[document.querySelector('#a').value, window.hit]") == [
            "typed",
            1,
        ]


@pytest.mark.browser
async def test_a_shown_page_is_only_as_tall_as_its_window(browser: Browser) -> None:
    # A window the user finishes a form in can be shorter than the viewport hidden runs use;
    # the page must know, or its bottom (and a submit button kept there) is out of reach.
    heights = {}
    for shown in (False, True):
        context = await new_context(browser, shown=shown)
        page = await context.new_page()
        try:
            cdp = await context.new_cdp_session(page)
            window = await cdp.send("Browser.getWindowForTarget")
            await cdp.send(
                "Browser.setWindowBounds",
                {"windowId": window["windowId"], "bounds": {"width": 1100, "height": 700}},
            )
            heights[shown] = await page.evaluate("innerHeight")
        finally:
            await context.close()

    assert heights[False] == 900
    assert heights[True] <= 700


async def test_a_page_that_never_answers_stays_out_of_the_trace(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(browser_module, "_RESUME_CHECK_S", 0.1)
    started: list[bool] = []

    class Tracing:
        async def start(self, **_: object) -> None:
            started.append(True)

    class Context:
        tracing = Tracing()

    class StuckPage:
        @property
        def frames(self) -> list["StuckPage"]:
            return [self]

        def is_closed(self) -> bool:
            return False

        async def evaluate(self, *_: object) -> bool:
            await asyncio.Event().wait()
            return False

    trace = _Trace(cast(BrowserContext, Context()), tmp_path / "trace")
    await asyncio.wait_for(trace.resume(cast(Page, StuckPage())), timeout=5)

    assert not trace.recording
    assert started == []


async def test_a_frame_gone_before_the_check_does_not_keep_the_trace_off(tmp_path: Path) -> None:
    started: list[bool] = []

    class Tracing:
        async def start(self, **_: object) -> None:
            started.append(True)

    class Context:
        tracing = Tracing()

    class Frame:
        def __init__(self, detached: bool) -> None:
            self.detached = detached

        def is_detached(self) -> bool:
            return self.detached

        async def evaluate(self, *_: object) -> bool:
            if self.detached:
                raise PlaywrightError("Frame was detached")
            return False

    class FramedPage:
        @property
        def frames(self) -> list[Frame]:
            return [Frame(False), Frame(True)]

        def is_closed(self) -> bool:
            return False

    trace = _Trace(cast(BrowserContext, Context()), tmp_path / "trace")
    await trace.resume(cast(Page, FramedPage()))

    assert trace.recording
    assert started == [True]


# Oracle's six code boxes, one digit each, beside fields of the form's own, one of them hidden
# with a digit of the code; the step drawn after the code leaves the boxes in the page, hidden.
CODE_BOXES = (
    "<div id=pin>"
    + "".join(f"<input id=d{n} maxlength=1>" for n in range(6))
    + "<input id=other value=2></div>"
    "<input type=hidden id=flag value=1><input type=checkbox id=tick value=3>"
)


@pytest.mark.browser
@pytest.mark.parametrize("hide", ["display:none", "visibility:hidden"])
async def test_the_trace_picks_up_again_once_the_code_boxes_are_hidden(
    browser: Browser, tmp_path: Path, hide: str
) -> None:
    async with application_session(browser, tmp_path, "code") as session:
        page = session.page
        await page.set_content(CODE_BOXES)
        trace = _TRACES[id(session.context)]
        async with session.untraced("123456"):
            for n, digit in enumerate("123456"):
                await page.fill(f"#d{n}", digit)
        assert not trace.recording

        await page.evaluate(f"document.querySelector('#pin').style = '{hide}'")
        await session.retrace()

        assert trace.recording
        values = "[...document.querySelectorAll('input')].map((el) => el.value)"
        assert await page.evaluate(values) == ["", "", "", "", "", "", "2", "1", "3"]


@pytest.mark.browser
async def test_the_trace_stays_off_while_hidden_boxes_hold_the_code_in_their_markup(
    browser: Browser, tmp_path: Path
) -> None:
    # React writes a box's value into its value attribute too, which a trace records.
    async with application_session(browser, tmp_path, "code") as session:
        page = session.page
        await page.set_content(CODE_BOXES)
        async with session.untraced("123456"):
            for n, digit in enumerate("123456"):
                await page.fill(f"#d{n}", digit)
                await page.evaluate(
                    f"document.querySelector('#d{n}').setAttribute('value', {digit})"
                )

        await page.evaluate("document.querySelector('#pin').style = 'display:none'")
        await session.retrace()

        assert not _TRACES[id(session.context)].recording
        assert await page.input_value("#d5") == "6"


@pytest.mark.browser
async def test_the_trace_stays_off_while_the_code_boxes_still_show(
    browser: Browser, tmp_path: Path
) -> None:
    async with application_session(browser, tmp_path, "code") as session:
        page = session.page
        await page.set_content(CODE_BOXES)
        async with session.untraced("123456"):
            for n, digit in enumerate("123456"):
                await page.fill(f"#d{n}", digit)

        await session.retrace()

        assert not _TRACES[id(session.context)].recording
        assert await page.input_value("#d5") == "6"
