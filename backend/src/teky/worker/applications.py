import asyncio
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
from arq.constants import in_progress_key_prefix, job_key_prefix
from playwright.async_api import Browser, async_playwright

from teky.apply import windows_chrome
from teky.apply.adapters import Accounts, adapter_for
from teky.apply.adapters.oracle import ORACLE_CODE, OracleAdapter
from teky.apply.browser import (
    ApplySession,
    application_session,
    hide_window,
    open_browser,
    show_window,
)
from teky.apply.profile import ProfileError, load_profile
from teky.config import Settings
from teky.db.models import Application, Job
from teky.domain.applications import ApplicationStatus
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


def apply_timeout(settings: Settings) -> int:
    """A prepare or submit job's timeout: room past the deadline, which a wait for an emailed
    code pushes back, to launch and close the browser and record the outcome."""
    return int(settings.apply_deadline + applying.MAIL_WAIT_S) + 120


# Each deferral counts as a try. Ten Oracle applications queued at midnight go through one at a
# time (_oracle_gate): the last may wait for the other nine, each up to apply_timeout (755 s)
# plus up to 120 s of the gate left free until a deferred job's timer fires, at least 60 s
# between tries, so 132 deferrals and its run. The last try runs whatever the slots or the gate,
# rather than fail unprepared.
PREPARE_MAX_TRIES = 150

# Prepares running in this worker process; one event loop, so no lock.
_preparing: set[str] = set()


async def prepare_application(
    ctx: dict[str, Any], application_id: str, unchanged_since: str | None = None
) -> str | None:
    """With `unchanged_since`, the retry after Oracle's code never came: it runs only if
    nothing has happened to the application since (see _retry_missed_code)."""
    settings = ctx["settings"]
    if settings.demo:
        log.info("worker.demo_skips_browser", application_id=application_id)
        return None
    if (master := master_resume(settings, "worker.prepare_no_master")) is None:
        return None
    if unchanged_since is not None and not await _still_missing_code(
        ctx, application_id, unchanged_since
    ):
        log.info("worker.code_retry_skipped", application_id=application_id)
        return None
    last_try = ctx.get("job_try", 1) >= PREPARE_MAX_TRIES
    if application_id in _preparing:
        # His click and an automatic retry: the second waits for the first, never beside it.
        if last_try:
            log.info("worker.prepare_already_running", application_id=application_id)
            return None
        log.info("worker.prepare_deferred", application_id=application_id, reason="running")
        raise Retry(defer=random.uniform(60, 120))
    if len(_preparing) >= settings.prepare_slots and not last_try:
        # Not waited out here: a waiting job holds one of arq's job slots, which the cron jobs
        # need. The jitter spreads a batch out.
        log.info("worker.prepare_deferred", application_id=application_id)
        raise Retry(defer=random.uniform(60, 120))
    async with _oracle_gate(ctx, application_id, apply_timeout(settings)) as free:
        if not free and not last_try:
            log.info("worker.prepare_deferred", application_id=application_id, reason="oracle")
            raise Retry(defer=random.uniform(60, 120))
        return await _prepare(ctx, application_id, master, oracle_mail=free)


async def _prepare(
    ctx: dict[str, Any], application_id: str, master: Any, *, oracle_mail: bool = True
) -> str | None:
    settings = ctx["settings"]
    _preparing.add(application_id)
    # Each Oracle code wait's outcome, True where the code never came.
    missed: list[bool] = []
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
                verify_source=_verify_source(ctx, missed, oracle_mail=oracle_mail),
            )
    except (InvalidTransition, WrongChannel) as exc:
        log.info("worker.prepare_skipped", application_id=application_id, reason=str(exc))
        return None
    finally:
        _preparing.discard(application_id)
    if missed and missed[-1]:
        await _retry_missed_code(ctx, application_id)
    return str(form.id) if form else None


# Oracle may just have been slow to mail the code, so the prepare is tried once more by itself,
# but only once a day: an inbox the code never reaches mustn't send code after code.
_CODE_RETRY_AFTER = timedelta(minutes=10)
_CODE_RETRY_EVERY = timedelta(days=1)


async def _retry_missed_code(ctx: dict[str, Any], application_id: str) -> None:
    if (seen := await _missing_code(ctx, application_id)) is None:
        return
    redis = ctx["redis"]
    if not await redis.set(f"teky:code-retry:{application_id}", "1", ex=_CODE_RETRY_EVERY, nx=True):
        log.info("worker.code_retry_spent", application_id=application_id)
        return
    await redis.enqueue_job(
        "prepare_application",
        application_id,
        seen,
        _job_id=f"prepare-code-retry:{application_id}",
        _defer_by=_CODE_RETRY_AFTER,
    )
    log.info("worker.code_retry_queued", application_id=application_id)


async def _missing_code(ctx: dict[str, Any], application_id: str) -> str | None:
    """When the application stopped on Oracle's code page and nothing else, its last change."""
    async with ctx["sessionmaker"]() as session:
        app = await session.get(Application, uuid.UUID(application_id))
    if (
        app is None
        or app.status is not ApplicationStatus.NEEDS_HUMAN
        or ORACLE_CODE not in (app.failure_reason or "")
    ):
        return None
    handed_off = app.handed_off_at.isoformat() if app.handed_off_at else ""
    return f"{app.updated_at.isoformat()}|{handed_off}"


async def _still_missing_code(ctx: dict[str, Any], application_id: str, seen: str) -> bool:
    """Whether a retry may run: he hasn't prepared it again, handed it off or changed it since,
    and no prepare or hand-off of it is running or queued."""
    if application_id in _preparing:
        return False
    jobs = (f"handoff:{application_id}", f"prepare:{application_id}")
    keys = [f"{prefix}{job}" for job in jobs for prefix in (in_progress_key_prefix, job_key_prefix)]
    if await ctx["redis"].exists(*keys):
        return False
    return await _missing_code(ctx, application_id) == seen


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


def _verify_source(
    ctx: dict[str, Any], missed: list[bool] | None = None, *, oracle_mail: bool = True
) -> applying.VerifySource:
    """Reads the inbox; each Oracle code wait notes in `missed` whether the code never came.
    Without `oracle_mail` (a last try that ran without the Oracle gate) no Oracle code is read,
    since another application's code could be in the same window: a person finishes."""

    async def from_gmail(
        tenant: str,
        since: datetime,
        *,
        reset: bool = False,
        company: str = "",
        digits: int | None = None,
        resend: applying.Resend | None = None,
    ) -> str | None:
        if security_codes.oracle_tenant(tenant) and not reset:
            if not oracle_mail:
                log.info("worker.oracle_code_unread_without_gate")
                return None
            found = await _read_mail(
                ctx,
                "worker.verify_gmail_unavailable",
                lambda gmail: security_codes.wait_for_oracle_code(
                    gmail, since, company=company, digits=digits, resend=resend
                ),
            )
            if missed is not None:
                missed.append(found.missed)
            return found.code
        return await _read_mail(
            ctx,
            "worker.verify_gmail_unavailable",
            lambda gmail: security_codes.wait_for_verification(
                gmail, tenant, since, timeout_s=120, reset=reset
            ),
        )

    return from_gmail


_ORACLE_GATE = "teky:oracle-gate"
_GATE_LOOK_S = 5.0


async def _goes_to_oracle(ctx: dict[str, Any], application_id: str) -> bool:
    async with ctx["sessionmaker"]() as session:
        app = await session.get(Application, uuid.UUID(application_id))
        job = await session.get(Job, app.job_id) if app is not None else None
    return job is not None and OracleAdapter.matches(job.apply_url)


@asynccontextmanager
async def _oracle_gate(
    ctx: dict[str, Any], application_id: str, hold_s: float, *, wait_s: float = 0
) -> AsyncIterator[bool]:
    """Held from before an Oracle application's page opens to the end of its job, so only one
    has a code on its way at a time: Oracle's code mail names neither the job nor reliably the
    employer. True once held, or for any other site; False when another job held it for all
    of `wait_s`. It runs out by itself after `hold_s` if its worker dies."""
    if not await _goes_to_oracle(ctx, application_id):
        yield True
        return
    redis = ctx["redis"]
    token = uuid.uuid4().hex
    loop = asyncio.get_running_loop()
    end = loop.time() + wait_s
    while not await redis.set(_ORACLE_GATE, token, nx=True, px=int(hold_s * 1000)):
        if (left := end - loop.time()) <= 0:
            log.info("worker.oracle_gate_busy", application_id=application_id)
            yield False
            return
        await asyncio.sleep(min(_GATE_LOOK_S, left))
    try:
        yield True
    finally:
        # Only its own: past its expiry, another job may hold it now.
        if await redis.get(_ORACLE_GATE) in (token, token.encode()):
            await redis.delete(_ORACLE_GATE)


def _adapters(ctx: dict[str, Any]) -> AdapterFor:
    """Adapters that can make and use Workday accounts and kept sign-ins (IBM's Google login),
    when there's a key to keep them with and, for Workday, an email to make them for
    (TEKY_ATS_ACCOUNT_EMAIL, else the profile's). Taleo gets the accounts only with
    TEKY_TALEO_ACCOUNTS. Oracle's email page gets the profile's email, and its terms box is
    ticked only when his Settings allow terms boxes."""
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
    return functools.partial(
        applicant,
        accounts=accounts,
        sign_ins=sign_ins,
        taleo_accounts=accounts if settings.taleo_accounts else None,
    )


async def submit_application(ctx: dict[str, Any], application_id: str) -> str:
    settings = ctx["settings"]
    if settings.demo:
        log.info("worker.demo_skips_browser", application_id=application_id)
        return "demo"
    # Reread every run, like ingest, so a changed daily cap applies right away.
    if (prefs := preferences(settings, "worker.submit_not_configured")) is None:
        return "not_configured"
    async with _oracle_gate(ctx, application_id, apply_timeout(settings)) as free:
        if not free:
            # Still approved, so the sweep queues it again within ten minutes.
            log.info("worker.submit_deferred", application_id=application_id, reason="oracle")
            return "oracle_busy"
        return await _submit(ctx, application_id, prefs)


async def _submit(ctx: dict[str, Any], application_id: str, prefs: Any) -> str:
    settings = ctx["settings"]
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


def _handoff_gate_wait(settings: Settings) -> float:
    return apply_timeout(settings) + 60


def handoff_timeout(settings: Settings) -> int:
    """The window's time with him, and room to open and close it, after any wait for the
    Oracle gate."""
    return 1800 + 300 + int(_handoff_gate_wait(settings))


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

    # He asked for this window now, so it waits out another Oracle application's turn.
    gate = _oracle_gate(
        ctx, application_id, handoff_timeout(settings), wait_s=_handoff_gate_wait(settings)
    )
    try:
        async with gate as free:
            if not free:
                return "oracle_busy"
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
