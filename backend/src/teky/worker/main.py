import asyncio
import contextlib
import dataclasses
import functools
import random
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import UTC, datetime, timedelta
from time import monotonic
from typing import Any, ClassVar
from zoneinfo import ZoneInfo

import structlog
from arq import cron, func
from arq.connections import RedisSettings
from arq.cron import CronJob
from arq.worker import Function
from playwright.async_api import Browser, async_playwright
from prometheus_client import start_http_server

from teky.apply import windows_chrome
from teky.apply.adapters import Accounts, adapter_for
from teky.apply.browser import (
    ApplySession,
    application_session,
    has_display,
    hide_window,
    open_browser,
    show_window,
)
from teky.apply.profile import ProfileError, load_profile
from teky.ats.board_search import find_boards
from teky.config import Settings, get_settings, secret_value
from teky.db.locks import Lock, advisory_lock
from teky.db.session import create_engine, create_sessionmaker
from teky.domain.state import InvalidTransition
from teky.http import create_http_client
from teky.ingest import adzuna
from teky.ingest.gmail import GmailAuthError, GmailClient
from teky.ingest.service import open_gmail
from teky.ingest.tokens import TokenCipher, TokenStoreError
from teky.llm.factory import create_llm
from teky.logging import configure_logging
from teky.observability.tracing import configure_tracing, instrument_engine, traced_task
from teky.preferences import Preferences, PreferencesError, load_preferences
from teky.queue import enqueue_prepare, enqueue_submit, enqueue_suggest_outreach
from teky.resume.models import load_master
from teky.services import (
    applying,
    board_polling,
    confirmations,
    contacts,
    notifications,
    outreach,
    outside_applications,
    security_codes,
    suggestions,
    watchlist,
)
from teky.services.applying import AdapterFor, OpenWorkspace, WrongChannel
from teky.services.ats_accounts import AccountStore
from teky.services.gmail_access import queue_expiry_reminder
from teky.services.ingestion import (
    IngestionReport,
    RunStatus,
    record_run,
    rescore_described,
    run_ingestion,
)
from teky.services.notifications import batch_window, has_due, open_notifier, schedule_digest
from teky.services.sign_ins import SignInStore
from teky.services.tailoring import tailor_application

log = structlog.get_logger()


async def tailor(ctx: dict[str, Any], application_id: str) -> str | None:
    version = await tailor_application(
        ctx["sessionmaker"],
        uuid.UUID(application_id),
        llm=ctx["llm"],
        master=ctx["master"],
        settings=ctx["settings"],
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


async def prepare_application(ctx: dict[str, Any], application_id: str) -> str | None:
    settings = ctx["settings"]
    if settings.demo:
        log.info("worker.demo_skips_browser", application_id=application_id)
        return None
    try:
        async with _browsing(settings, "prepare") as open_workspace:
            form = await applying.prepare_application(
                ctx["sessionmaker"],
                uuid.UUID(application_id),
                settings=settings,
                master=ctx["master"],
                llm=ctx["llm"],
                open_workspace=open_workspace,
                adapter_for=_adapters(ctx),
                verify_source=_verify_source(ctx),
            )
    except (InvalidTransition, WrongChannel) as exc:
        log.info("worker.prepare_skipped", application_id=application_id, reason=str(exc))
        return None
    return str(form.id) if form else None


async def _with_gmail[T](
    ctx: dict[str, Any], event: str, work: Callable[[GmailClient], Awaitable[T]]
) -> T | None:
    # None, logged as `event`, when Gmail can't be opened or stops answering part-way.
    try:
        async with open_gmail(ctx["sessionmaker"], ctx["settings"]) as gmail:
            return await work(gmail)
    except (GmailAuthError, TokenStoreError) as exc:
        log.error(event, error=str(exc))
        return None


def _code_source(ctx: dict[str, Any]) -> applying.CodeSource:
    async def from_gmail(company: str, since: datetime) -> str | None:
        return await _with_gmail(
            ctx,
            "worker.code_gmail_unavailable",
            # Short of the submit deadline, which also covers the refill and resubmit.
            lambda gmail: security_codes.wait_for_code(gmail, company, since, timeout_s=150),
        )

    return from_gmail


def _verify_source(ctx: dict[str, Any]) -> applying.VerifySource:
    async def from_gmail(tenant: str, since: datetime) -> str | None:
        return await _with_gmail(
            ctx,
            "worker.verify_gmail_unavailable",
            lambda gmail: security_codes.wait_for_verification(gmail, tenant, since, timeout_s=120),
        )

    return from_gmail


def _adapters(ctx: dict[str, Any]) -> AdapterFor:
    """Adapters that can make and use Workday accounts and kept sign-ins (IBM's Google login),
    when there's a key to keep them with and, for Workday, a profile email to make them for."""
    settings = ctx["settings"]
    accounts: Accounts | None
    try:
        cipher = TokenCipher(settings)
    except TokenStoreError as exc:
        log.warning("worker.no_ats_accounts", error=str(exc))
        return functools.partial(adapter_for, accounts=None)
    sign_ins = SignInStore(settings.sign_ins_dir, cipher)
    try:
        accounts = AccountStore(
            ctx["sessionmaker"], cipher, load_profile(settings.profile_path).email
        )
    except ProfileError as exc:
        log.warning("worker.no_ats_accounts", error=str(exc))
        accounts = None
    return functools.partial(adapter_for, accounts=accounts, sign_ins=sign_ins)


def _preferences(settings: Settings, event: str) -> Preferences | None:
    try:
        return load_preferences(settings.preferences_path)
    except PreferencesError as exc:
        log.error(event, error=str(exc))
        return None


def _polling_prefs(settings: Settings, event: str) -> Preferences | None:
    # None when Teky shouldn't look for jobs itself: a demo, no preferences, or polling off.
    if settings.demo:
        return None
    prefs = _preferences(settings, event)
    if prefs is None or not prefs.discovery.poll_boards:
        return None
    return prefs


async def submit_application(ctx: dict[str, Any], application_id: str) -> str:
    settings = ctx["settings"]
    if settings.demo:
        log.info("worker.demo_skips_browser", application_id=application_id)
        return "demo"
    # Reread every run, like ingest, so a changed daily cap applies right away.
    if (prefs := _preferences(settings, "worker.submit_not_configured")) is None:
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
    if settings.demo or not (windows_chrome.available() or has_display()):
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
    """Queue what a lost enqueue (or yesterday's cap) left waiting, hand submits a dead worker
    left in flight to a person, and suggest outreach for applications that just went in."""
    settings = ctx["settings"]
    sessionmaker = ctx["sessionmaker"]
    queue = ctx["redis"]
    async with _scheduled_run(
        ctx, "worker.sweep_applications_skipped", late_after=timedelta(minutes=10)
    ) as running:
        if not running:
            return {"skipped": 1}
        counts = {"prepare": 0, "submit": 0, "suggest": 0}
        async with sessionmaker() as session, session.begin():
            counts["recovered"] = len(
                await applying.recover_stuck_submits(session, settings=settings)
            )
        async with sessionmaker() as session:
            to_prepare = await applying.due_for_prepare(session)
            try:
                prefs = load_preferences(settings.preferences_path)
            except PreferencesError:
                to_submit, to_suggest = [], []
            else:
                to_submit = await applying.due_for_submit(session, prefs=prefs)
                auto = prefs.outreach.auto_suggest
                to_suggest = await suggestions.due_for_suggestions(session) if auto else []
        for app_id in to_prepare:
            counts["prepare"] += await enqueue_prepare(queue, app_id)
        for app_id in to_submit:
            counts["submit"] += await enqueue_submit(queue, app_id)
        for app_id in to_suggest:
            # Marked only once queued; the job id keeps a re-queue after a crash from doubling up.
            await enqueue_suggest_outreach(queue, app_id)
            async with sessionmaker() as session, session.begin():
                counts["suggest"] += await suggestions.mark_suggested(session, app_id)
        return counts


async def send_outreach(ctx: dict[str, Any]) -> dict[str, Any]:
    settings = ctx["settings"]
    sessionmaker = ctx["sessionmaker"]
    if (prefs := _preferences(settings, "worker.outreach_not_configured")) is None:
        return {}
    async with _scheduled_run(
        ctx, "worker.send_outreach_skipped", late_after=timedelta(minutes=5)
    ) as running:
        if not running:
            return {"skipped": 1}
        try:
            async with open_gmail(sessionmaker, settings) as gmail:
                report = await outreach.send_due_emails(sessionmaker, gmail, prefs=prefs)
        except (GmailAuthError, TokenStoreError) as exc:
            log.error("worker.outreach_gmail_unavailable", error=str(exc))
            return {"blocked": await outreach.flag_blocked(sessionmaker, prefs=prefs) or str(exc)}
        counts: dict[str, Any] = {o.value: report.count(o) for o in outreach.SendOutcome}
        if report.blocked:
            counts["blocked"] = report.blocked
        return counts


async def track_outreach(ctx: dict[str, Any]) -> dict[str, int]:
    settings = ctx["settings"]
    sessionmaker = ctx["sessionmaker"]
    if (prefs := _preferences(settings, "worker.outreach_not_configured")) is None:
        return {}
    async with _scheduled_run(
        ctx, "worker.track_outreach_skipped", late_after=timedelta(minutes=15)
    ) as running:
        if not running:
            return {"skipped": 1}
        async with sessionmaker() as session, session.begin():
            counts = {"recovered": len(await outreach.recover_stuck_sends(session))}
        async with sessionmaker() as session, session.begin():
            counts["scheduled"] = len(await outreach.schedule_approved(session, prefs=prefs))
        check_ins = await outreach.draft_due_check_ins(
            sessionmaker, llm=ctx["llm"], master=ctx["master"], settings=settings, prefs=prefs
        )
        counts["check_ins"] = len(check_ins)
        report = await _with_gmail(
            ctx,
            "worker.outreach_gmail_unavailable",
            lambda gmail: outreach.track_replies(sessionmaker, gmail),
        )
        if report is None:
            return counts
        counts |= {"checked": report.checked, "replied": len(report.replied)}
        counts["bounced"] = len(report.bounced)
        follow_ups = await outreach.draft_due_follow_ups(
            sessionmaker, llm=ctx["llm"], master=ctx["master"], settings=settings, prefs=prefs
        )
        counts["follow_ups"] = len(follow_ups)
        return counts


async def dispatch_notifications(ctx: dict[str, Any]) -> dict[str, int]:
    # No late skip: after a long sleep arq replays missed slots one per heartbeat, and a waiting
    # email shouldn't sit behind them. A replay with nothing due costs one query.
    sessionmaker = ctx["sessionmaker"]
    settings = ctx["settings"]
    async with sessionmaker() as session:
        if not await has_due(session, window=batch_window(settings)):
            return {}
    async with open_notifier(sessionmaker, settings) as notifier:
        if notifier is None:
            return {}
        report = await notifications.dispatch_notifications(
            sessionmaker, notifier, settings=settings
        )
    return {"sent": report.sent, "retrying": report.retrying, "failed": report.failed}


async def daily_digest(ctx: dict[str, Any]) -> bool:
    settings = ctx["settings"]
    try:
        zone = load_preferences(settings.preferences_path).zone
    except PreferencesError:
        zone = ZoneInfo("UTC")
    return await schedule_digest(ctx["sessionmaker"], settings=settings, zone=zone)


async def confirm_applications(ctx: dict[str, Any]) -> int:
    """Mark submits the page couldn't confirm as in, once the ATS's email says so."""
    settings = ctx["settings"]
    sessionmaker = ctx["sessionmaker"]
    if settings.demo:
        return 0
    async with _scheduled_run(
        ctx, "worker.confirm_applications_skipped", late_after=timedelta(minutes=10)
    ) as running:
        if not running:
            return 0
        async with sessionmaker() as session:
            # Most runs have nothing waiting, and then Gmail isn't touched at all.
            if not await confirmations.awaiting_confirmation(session, now=datetime.now(UTC)):
                return 0
        confirmed = await _with_gmail(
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
    async with _scheduled_run(
        ctx, "worker.import_outside_applications_skipped", late_after=timedelta(minutes=60)
    ) as running:
        if not running:
            return 0
        recorded = await _with_gmail(
            ctx,
            "worker.outside_gmail_unavailable",
            lambda gmail: outside_applications.import_from_email(
                sessionmaker, gmail, llm=ctx["llm"], settings=settings
            ),
        )
        return len(recorded) if recorded is not None else 0


async def remind_gmail_expiry(ctx: dict[str, Any]) -> bool:
    settings = ctx["settings"]
    if settings.demo:
        return False
    async with _scheduled_run(
        ctx, "worker.remind_gmail_expiry_skipped", late_after=timedelta(minutes=60)
    ) as running:
        if not running:
            return False
        return await queue_expiry_reminder(ctx["sessionmaker"], settings=settings)


async def ingest(ctx: dict[str, Any]) -> dict[str, Any]:
    settings = ctx["settings"]
    late_after = timedelta(minutes=settings.ingest_interval_minutes)
    async with _scheduled_run(ctx, "worker.ingest_skipped", late_after=late_after) as running:
        if not running:
            return {"skipped": 1}
        await asyncio.sleep(random.uniform(0, settings.ingest_jitter_seconds))
        return await ingest_now(ctx)


async def ingest_now(ctx: dict[str, Any]) -> dict[str, Any]:
    settings = ctx["settings"]
    sessionmaker = ctx["sessionmaker"]
    try:
        # Reread every run, so edits to the file apply without restarting the worker.
        prefs = load_preferences(settings.preferences_path)
        async with AsyncExitStack() as stack:
            gmail = None
            gmail_error: GmailAuthError | TokenStoreError | None = None
            try:
                gmail = await stack.enter_async_context(open_gmail(sessionmaker, settings))
            except (GmailAuthError, TokenStoreError) as exc:
                # Demo mode never has a mailbox; it stays a no-op there, as before.
                if settings.demo:
                    raise
                # Jobs from board polls still need scoring and applying to without a mailbox.
                log.warning("worker.ingest_without_gmail", error=str(exc))
                gmail_error = exc
            report = await run_ingestion(
                sessionmaker,
                gmail,
                ctx["http"],
                llm=ctx["llm"],
                queue=ctx["redis"],
                settings=settings,
                prefs=prefs,
                master=ctx["master"],
                gmail_error=gmail_error,
            )
    except (PreferencesError, GmailAuthError, TokenStoreError) as exc:
        log.error("worker.ingest_not_configured", error=str(exc))
        report = IngestionReport(status=RunStatus.FAILED)
        report.add_error("setup", exc)
        await record_run(sessionmaker, report)
    return report.payload()


def _late_by(ctx: dict[str, Any], late_after: timedelta) -> timedelta | None:
    # arq names a cron job after its slot, "<name>:<unix ms>". Waking from sleep, it enqueues
    # every slot it missed, oldest first, one per heartbeat. Those older than about one period
    # are skipped, so the newest missed slot is the first to run. Measured at enqueueing, so a
    # job that merely waited for a free worker runs.
    try:
        slot = datetime.fromtimestamp(int(ctx["job_id"].rsplit(":", 1)[1]) / 1000, UTC)
    except (KeyError, AttributeError, IndexError, ValueError, OverflowError, OSError):
        return None
    enqueued = ctx.get("enqueue_time")
    late = (enqueued if isinstance(enqueued, datetime) else datetime.now(UTC)) - slot
    return late if late > late_after else None


@asynccontextmanager
async def _scheduled_run(
    ctx: dict[str, Any], event: str, *, late_after: timedelta, key: Lock | None = None
) -> AsyncIterator[bool]:
    if (late := _late_by(ctx, late_after)) is not None:
        log.info(event, reason="late", late_minutes=int(late.total_seconds() // 60))
        yield False
        return
    if key is None:
        yield True
        return
    async with advisory_lock(ctx["sessionmaker"], key) as acquired:
        if not acquired:
            log.info(event, reason="running")
        yield acquired


async def poll_boards(ctx: dict[str, Any]) -> dict[str, int]:
    settings = ctx["settings"]
    if (prefs := _polling_prefs(settings, "worker.poll_not_configured")) is None:
        return {}
    async with _scheduled_run(
        ctx, "worker.poll_boards_skipped", late_after=timedelta(minutes=30), key=Lock.POLL_BOARDS
    ) as running:
        if not running:
            return {"skipped": 1}
        # Stops starting boards early enough to finish the one under way before arq cancels it.
        deadline = monotonic() + _POLL_TIMEOUT - 120
        # Companies named in preferences join the watchlist first, so a new one is polled this run.
        async with ctx["sessionmaker"]() as session, session.begin():
            await watchlist.sync_preference_companies(
                session, ctx["http"], settings, prefs.discovery.companies, deadline=deadline
            )
        # New jobs wait unscored until the next ingest run, which scores whatever came in.
        async with ctx["sessionmaker"]() as session:
            results = await board_polling.poll_due_boards(
                session,
                ctx["http"],
                ctx["llm"],
                settings,
                prefs,
                now=datetime.now(UTC),
                deadline=deadline,
            )
    return {
        "boards": len(results),
        "failed": sum(r.error is not None for r in results),
        "new": sum(r.new for r in results),
        "closed": sum(r.closed for r in results),
    }


async def search_boards(ctx: dict[str, Any]) -> dict[str, int]:
    settings = ctx["settings"]
    if (prefs := _polling_prefs(settings, "worker.board_search_not_configured")) is None:
        return {}
    if secret_value(settings.brave_api_key) is None:
        log.info("worker.board_search_no_key")
        return {}
    # Weekly, so slots can't pile up. Up to six days late it still runs, rather than
    # lose the week.
    async with _scheduled_run(
        ctx, "worker.search_boards_skipped", late_after=timedelta(days=6)
    ) as running:
        if not running:
            return {"skipped": 1}
        # A remote search shouldn't be narrowed to one city.
        location = prefs.locations[0] if prefs.locations and not prefs.remote_ok else None
        async with ctx["sessionmaker"]() as session:
            known = await watchlist.known_boards(session)
        # Stops early with a margin below the arq timeout, so what was found is still saved.
        deadline = monotonic() + _SEARCH_TIMEOUT - 120
        boards = await find_boards(
            ctx["http"],
            settings,
            prefs.titles,
            limit=settings.board_search_queries_per_week,
            location=location,
            known=known,
            deadline=deadline,
        )
        async with ctx["sessionmaker"]() as session, session.begin():
            added = await watchlist.watch_searched_boards(
                session, boards, max_new=settings.board_search_max_new_per_week
            )
        return {"found": len(boards), "added": added}


async def poll_adzuna(ctx: dict[str, Any]) -> dict[str, int]:
    settings = ctx["settings"]
    if (prefs := _polling_prefs(settings, "worker.adzuna_not_configured")) is None:
        return {}
    if settings.adzuna_app_id is None or secret_value(settings.adzuna_app_key) is None:
        log.info("worker.adzuna_no_key")
        return {}
    # New jobs wait unscored until the next ingest run, which links them to the company's ATS
    # and scores them like an alert's.
    async with _scheduled_run(
        ctx, "worker.poll_adzuna_skipped", late_after=timedelta(minutes=30), key=Lock.POLL_ADZUNA
    ) as running:
        if not running:
            return {"skipped": 1}
        return await adzuna.ingest(ctx["sessionmaker"], ctx["http"], settings, prefs)


async def rescore_job(ctx: dict[str, Any], job_id: str) -> dict[str, Any]:
    settings = ctx["settings"]
    if (prefs := _preferences(settings, "worker.rescore_not_configured")) is None:
        return {}
    report = await rescore_described(
        ctx["sessionmaker"],
        uuid.UUID(job_id),
        ctx["http"],
        llm=ctx["llm"],
        queue=ctx["redis"],
        settings=settings,
        prefs=prefs,
        master=ctx["master"],
    )
    return report.payload()


async def discover_contacts(
    ctx: dict[str, Any], company_id: str, application_id: str | None = None
) -> int:
    ranked = await contacts.discover_contacts(
        ctx["sessionmaker"],
        uuid.UUID(company_id),
        uuid.UUID(application_id) if application_id else None,
        http=ctx["http"],
        llm=ctx["llm"],
        settings=ctx["settings"],
        school=contacts.candidate_school(ctx["settings"], ctx["master"]),
    )
    return len(ranked)


async def suggest_outreach(ctx: dict[str, Any], application_id: str) -> int:
    settings = ctx["settings"]
    if (prefs := _preferences(settings, "worker.suggest_not_configured")) is None:
        return 0
    drafted = await suggestions.suggest_outreach(
        ctx["sessionmaker"],
        uuid.UUID(application_id),
        http=ctx["http"],
        llm=ctx["llm"],
        master=ctx["master"],
        settings=settings,
        prefs=prefs,
    )
    return len(drafted)


async def startup(ctx: dict[str, Any]) -> None:
    settings = get_settings()
    configure_logging(settings.log_level, settings.log_json)
    tracing = configure_tracing(settings, "teky-worker")
    _serve_metrics(settings)
    engine = create_engine(str(settings.database_url))
    instrument_engine(engine, tracing)
    ctx["settings"] = settings
    ctx["engine"] = engine
    ctx["sessionmaker"] = create_sessionmaker(engine)
    ctx["llm"] = create_llm(settings)
    ctx["master"] = load_master(settings.resume_path)
    # One client for the worker, so its per-host rate limits hold across every task.
    ctx["http"] = create_http_client(settings)
    log.info("worker.started", resume=str(settings.resume_path))


def _serve_metrics(settings: Settings) -> None:
    if not settings.worker_metrics_port:
        return
    try:
        start_http_server(settings.worker_metrics_port, settings.worker_metrics_host)
    except OSError as exc:
        # Most likely a second worker on the same machine; it runs fine without its own metrics.
        log.warning("worker.metrics_unavailable", port=settings.worker_metrics_port, error=str(exc))
    else:
        log.info("worker.metrics", port=settings.worker_metrics_port)


def _instrumented(jobs: list[Function | CronJob]) -> list[Any]:
    return [
        dataclasses.replace(job, coroutine=traced_task(job.name, job.coroutine)) for job in jobs
    ]


async def shutdown(ctx: dict[str, Any]) -> None:
    await ctx["http"].aclose()
    await ctx["engine"].dispose()


_settings = get_settings()
_INGEST_TIMEOUT = 1800
# Room past the deadline to launch and close the browser and record the outcome.
_APPLY_TIMEOUT = int(_settings.apply_deadline) + 120
_HANDOFF_TIMEOUT = 1800 + 300
# Every request is rate limited per host, and GitHub alone can take a request per user.
_DISCOVER_TIMEOUT = 900
_POLL_TIMEOUT = 900
# Every new board a search turns up is probed, at the polite request rate.
_SEARCH_TIMEOUT = 1800
_ADZUNA_TIMEOUT = 600


class WorkerSettings:
    # The margin past the deadline leaves time to record the failure before arq cancels the job.
    functions: ClassVar = _instrumented(
        [
            func(tailor, keep_result=0, timeout=_settings.tailor_deadline + 60),
            func(ingest_now, keep_result=0, timeout=_INGEST_TIMEOUT),
            func(rescore_job, keep_result=0, timeout=600),
            func(prepare_application, keep_result=0, timeout=_APPLY_TIMEOUT),
            # One try: a rerun after a lost worker must not get near the submit button again.
            func(submit_application, keep_result=0, timeout=_APPLY_TIMEOUT, max_tries=1),
            # Half an hour for the user to finish, and never rerun: they'd get a second window.
            func(handoff_application, keep_result=0, timeout=_HANDOFF_TIMEOUT, max_tries=1),
            func(discover_contacts, keep_result=0, timeout=_DISCOVER_TIMEOUT),
            # Discovery, then two drafts from the smart model.
            func(suggest_outreach, keep_result=0, timeout=_DISCOVER_TIMEOUT + 300),
        ]
    )
    cron_jobs: ClassVar = _instrumented(
        [
            cron(
                ingest,
                minute=set(range(0, 60, _settings.ingest_interval_minutes)),
                timeout=_INGEST_TIMEOUT + _settings.ingest_jitter_seconds,
            ),
            cron(sweep_applications, minute=set(range(0, 60, 10)), timeout=60),
            cron(dispatch_notifications, minute=None, timeout=300, max_tries=1),
            # One try, like submit: a rerun shouldn't get near Gmail's send button again.
            cron(send_outreach, minute=set(range(2, 60, 5)), timeout=300, max_tries=1),
            cron(track_outreach, minute=set(range(7, 60, 15)), timeout=900, max_tries=1),
            # Hourly, and the job itself checks for the digest hour in the preferences timezone.
            cron(daily_digest, minute=0, timeout=120),
            # Hourly so the reminder lands about a day ahead; it still goes once per connection.
            cron(remind_gmail_expiry, minute=30, timeout=60),
            cron(confirm_applications, minute=set(range(4, 60, 10)), timeout=300, max_tries=1),
            cron(import_outside_applications, minute=17, timeout=600, max_tries=1),
            # One try: a run cut short resumes with the oldest boards next hour anyway.
            cron(poll_boards, minute=41, timeout=_POLL_TIMEOUT, max_tries=1),
            # One try, so a rerun never spends the Adzuna key's request allowance twice.
            cron(
                poll_adzuna,
                hour=set(range(0, 24, 2)),
                minute=23,
                timeout=_ADZUNA_TIMEOUT,
                max_tries=1,
            ),
            # Weekly, to stay inside the Brave key's monthly quota; one try for the same reason.
            cron(
                search_boards,
                weekday="mon",
                hour=6,
                minute=13,
                timeout=_SEARCH_TIMEOUT,
                max_tries=1,
            ),
        ]
    )
    # Every function keeps no result, but a job that dies past its tries (a worker restarted
    # mid-run) falls back to this. A kept result blocks requeueing under the same job id, so a
    # button like "Finish in a window" would stay dead for the hour arq keeps it by default.
    keep_result = 0
    on_startup = startup
    on_shutdown = shutdown
    redis_settings = RedisSettings.from_dsn(str(_settings.redis_url))
