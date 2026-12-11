import contextlib
import functools
import random
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import structlog
from arq import Retry
from playwright.async_api import Browser, async_playwright

from teky.apply import windows_chrome
from teky.apply.adapters import Accounts, adapter_for
from teky.apply.browser import (
    ApplySession,
    application_session,
    hide_window,
    open_browser,
    show_window,
)
from teky.apply.profile import ProfileError, load_profile
from teky.config import Settings
from teky.domain.enums import ResumeMode
from teky.domain.state import InvalidTransition
from teky.ingest.gmail import GmailAccessLapsed, GmailAuthError, GmailClient, GmailNotConnected
from teky.ingest.service import open_gmail
from teky.ingest.tokens import TokenCipher, TokenStoreError
from teky.services import applying, confirmations, outside_applications, security_codes, sweep
from teky.services.applying import AdapterFor, OpenWorkspace, WrongChannel
from teky.services.ats_accounts import AccountStore
from teky.services.sign_ins import SignInStore
from teky.services.tailoring import attach_original, resume_mode, tailor_application
from teky.worker.base import master_resume, preferences, scheduled_run, with_gmail

log = structlog.get_logger()


async def tailor(ctx: dict[str, Any], application_id: str) -> str | None:
    settings = ctx["settings"]
    app_id = uuid.UUID(application_id)
    if await resume_mode(ctx["sessionmaker"], app_id, settings) is ResumeMode.AS_IS:
        version = await attach_original(
            ctx["sessionmaker"], app_id, settings=settings, queue=ctx["redis"]
        )
    elif (master := master_resume(settings, "worker.tailor_no_master")) is None:
        version = None
    else:
        version = await tailor_application(
            ctx["sessionmaker"],
            app_id,
            llm=ctx["llm"],
            master=master,
            settings=settings,
            queue=ctx["redis"],
        )
    if version is None:
        log.warning("worker.tailor_failed", application_id=application_id)
        return None
    log.info("worker.tailored", application_id=application_id, resume_version_id=str(version.id))
    return str(version.id)


@asynccontextmanager
async def _browsing(settings: Settings, kind: str) -> AsyncIterator[OpenWorkspace]:
    # A browser per task, with a context of its own per application inside it. It's only
    # started once a page is wanted: a submit skipped or over the cap never needs one.
    allowed = frozenset(h.lower() for h in settings.http_allowed_private_hosts)
    async with contextlib.AsyncExitStack() as stack:
        browser: Browser | None = None

        @asynccontextmanager
        async def workspace(app_id: uuid.UUID) -> AsyncIterator[ApplySession]:
            nonlocal browser
            if browser is None:
                browser = await stack.enter_async_context(open_browser(settings))
            async with application_session(
                browser, settings.artifacts_dir, app_id, kind=kind, allowed_hosts=allowed
            ) as session:
                yield session

        yield workspace


# Each deferral counts as a try. Ten queued at midnight with two slots: one may wait for the
# other nine, five rounds of up to _APPLY_TIMEOUT (420 s) plus up to 120 s of a freed slot left
# idle, at least 60 s between tries, so 45 deferrals and its run. The last try runs whatever the
# slots, rather than fail unprepared.
PREPARE_MAX_TRIES = 50

# Prepares running in this worker process; one event loop, so no lock.
_preparing: set[str] = set()


async def prepare_application(ctx: dict[str, Any], application_id: str) -> str | None:
    settings = ctx["settings"]
    if settings.demo:
        log.info("worker.demo_skips_browser", application_id=application_id)
        return None
    if (master := master_resume(settings, "worker.prepare_no_master")) is None:
        return None
    if len(_preparing) >= settings.prepare_slots and ctx.get("job_try", 1) < PREPARE_MAX_TRIES:
        # Not waited out here: a waiting job holds one of arq's job slots, which the cron jobs
        # need. The jitter spreads a batch out.
        log.info("worker.prepare_deferred", application_id=application_id)
        raise Retry(defer=random.uniform(60, 120))
    _preparing.add(application_id)
    try:
        async with _browsing(settings, "prepare") as open_workspace:
            form = await applying.prepare_application(
                ctx["sessionmaker"],
                uuid.UUID(application_id),
                settings=settings,
                master=master,
                llm=ctx["llm"],
                open_workspace=open_workspace,
                adapter_for=_adapters(ctx),
                verify_source=_verify_source(ctx),
            )
    except (InvalidTransition, WrongChannel) as exc:
        log.info("worker.prepare_skipped", application_id=application_id, reason=str(exc))
        return None
    finally:
        _preparing.discard(application_id)
    return str(form.id) if form else None


async def _read_mail[T](
    ctx: dict[str, Any], event: str, work: Callable[[GmailClient], Awaitable[T]]
) -> T:
    # Unlike with_gmail, an inbox that can't be opened is raised, so the reason left for the
    # person says Gmail stopped it rather than that no email came.
    try:
        async with open_gmail(ctx["sessionmaker"], ctx["settings"]) as gmail:
            return await work(gmail)
    except (GmailAuthError, TokenStoreError) as exc:
        log.error(event, error=str(exc))
        if isinstance(exc, GmailAccessLapsed):
            raise applying.MailUnavailable("Gmail access lapsed") from exc
        if isinstance(exc, GmailNotConnected):
            raise applying.MailUnavailable("Gmail isn't connected") from exc
        # A key or stored-token problem, which connecting again in Settings may not fix.
        raise applying.MailUnavailable(
            "Teky couldn't open Gmail (see the worker log)", reconnect=False
        ) from exc


def _code_source(ctx: dict[str, Any]) -> applying.CodeSource:
    async def from_gmail(company: str, since: datetime) -> str | None:
        return await _read_mail(
            ctx,
            "worker.code_gmail_unavailable",
            # Short of the submit deadline, which also covers the refill and resubmit.
            lambda gmail: security_codes.wait_for_code(gmail, company, since, timeout_s=150),
        )

    return from_gmail


def _verify_source(ctx: dict[str, Any]) -> applying.VerifySource:
    async def from_gmail(tenant: str, since: datetime, *, reset: bool = False) -> str | None:
        return await _read_mail(
            ctx,
            "worker.verify_gmail_unavailable",
            lambda gmail: security_codes.wait_for_verification(
                gmail, tenant, since, timeout_s=120, reset=reset
            ),
        )

    return from_gmail


def _adapters(ctx: dict[str, Any]) -> AdapterFor:
    """Adapters that can make and use Workday accounts and kept sign-ins (IBM's Google login),
    when there's a key to keep them with and, for Workday, an email to make them for
    (TEKY_ATS_ACCOUNT_EMAIL, else the profile's). Oracle's email page gets the profile's
    email, and its terms box is ticked only when his Settings allow terms boxes."""
    settings = ctx["settings"]
    try:
        profile_email: str | None = load_profile(settings.profile_path).email
    except ProfileError:
        profile_email = None
    applicant = functools.partial(
        adapter_for, email=profile_email, tick_terms_boxes=applying.ticks_terms_boxes(settings)
    )
    accounts: Accounts | None
    try:
        cipher = TokenCipher(settings)
    except TokenStoreError as exc:
        log.warning("worker.no_ats_accounts", error=str(exc))
        return functools.partial(applicant, accounts=None)
    sign_ins = SignInStore(settings.sign_ins_dir, cipher)
    try:
        email = settings.ats_account_email or load_profile(settings.profile_path).email
        accounts = AccountStore(ctx["sessionmaker"], cipher, email)
    except ProfileError as exc:
        log.warning("worker.no_ats_accounts", error=str(exc))
        accounts = None
    return functools.partial(applicant, accounts=accounts, sign_ins=sign_ins)


async def submit_application(ctx: dict[str, Any], application_id: str) -> str:
    settings = ctx["settings"]
    if settings.demo:
        log.info("worker.demo_skips_browser", application_id=application_id)
        return "demo"
    # Reread every run, like ingest, so a changed daily cap applies right away.
    if (prefs := preferences(settings, "worker.submit_not_configured")) is None:
        return "not_configured"
    async with _browsing(settings, "submit") as open_workspace:
        outcome = await applying.submit_application(
            ctx["sessionmaker"],
            uuid.UUID(application_id),
            settings=settings,
            prefs=prefs,
            open_workspace=open_workspace,
            adapter_for=_adapters(ctx),
            code_source=_code_source(ctx),
            verify_source=_verify_source(ctx),
        )
    log.info("worker.submit", application_id=application_id, outcome=outcome)
    return outcome.value


async def handoff_application(ctx: dict[str, Any], application_id: str) -> str:
    settings = ctx["settings"]
    if not windows_chrome.can_open_window(settings):
        log.info("worker.handoff_skipped", application_id=application_id)
        return "no_window"

    @asynccontextmanager
    async def window(app_id: uuid.UUID) -> AsyncIterator[ApplySession]:
        # A window on the user's screen, and no trace of what they do in it. Under WSL, their
        # own Windows Chrome: WSLg's windows can stop showing up after the PC sleeps.
        async with contextlib.AsyncExitStack() as stack:
            if windows_chrome.available():
                playwright = await stack.enter_async_context(async_playwright())
                browser = await stack.enter_async_context(windows_chrome.windows_chrome(playwright))
            else:
                browser = await stack.enter_async_context(open_browser(settings, headless=False))
            session = await stack.enter_async_context(
                application_session(
                    browser, settings.artifacts_dir, app_id, trace=False, shown=True
                )
            )
            await hide_window(session.page)
            yield session

    try:
        outcome = await applying.hand_off(
            ctx["sessionmaker"],
            uuid.UUID(application_id),
            settings=settings,
            open_window=window,
            adapter_for=_adapters(ctx),
            reveal=show_window,
            code_source=_code_source(ctx),
            verify_source=_verify_source(ctx),
        )
    except (
        InvalidTransition,
        WrongChannel,
        applying.NothingPrepared,
        applying.AlreadyClicked,
    ) as exc:
        log.info("worker.handoff_refused", application_id=application_id, reason=str(exc))
        return "refused"
    log.info("worker.handoff", application_id=application_id, outcome=outcome)
    return outcome.value


async def sweep_applications(ctx: dict[str, Any]) -> dict[str, int]:
    async with scheduled_run(
        ctx, "worker.sweep_applications_skipped", late_after=timedelta(minutes=10)
    ) as running:
        if not running:
            return {"skipped": 1}
        return await sweep.sweep_applications(
            ctx["sessionmaker"], ctx["redis"], settings=ctx["settings"]
        )


async def confirm_applications(ctx: dict[str, Any]) -> int:
    """Mark submits the page couldn't confirm as in, once the ATS's email says so."""
    settings = ctx["settings"]
    sessionmaker = ctx["sessionmaker"]
    if settings.demo:
        return 0
    async with scheduled_run(
        ctx, "worker.confirm_applications_skipped", late_after=timedelta(minutes=10)
    ) as running:
        if not running:
            return 0
        async with sessionmaker() as session:
            # Most runs have nothing waiting, and then Gmail isn't touched at all.
            if not await confirmations.awaiting_confirmation(session, now=datetime.now(UTC)):
                return 0
        confirmed = await with_gmail(
            ctx,
            "worker.confirm_gmail_unavailable",
            lambda gmail: confirmations.confirm_by_email(sessionmaker, gmail),
        )
        return len(confirmed) if confirmed is not None else 0


async def import_outside_applications(ctx: dict[str, Any]) -> int:
    """Record what the user applied to themselves, from the companies' confirmation emails."""
    settings = ctx["settings"]
    sessionmaker = ctx["sessionmaker"]
    if settings.demo:
        return 0
    async with scheduled_run(
        ctx, "worker.import_outside_applications_skipped", late_after=timedelta(minutes=60)
    ) as running:
        if not running:
            return 0
        recorded = await with_gmail(
            ctx,
            "worker.outside_gmail_unavailable",
            lambda gmail: outside_applications.import_from_email(
                sessionmaker, gmail, llm=ctx["llm"], settings=settings
            ),
        )
        return len(recorded) if recorded is not None else 0
