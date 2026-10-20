import asyncio
import random
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any, ClassVar
from zoneinfo import ZoneInfo

import structlog
from arq import cron, func
from arq.connections import RedisSettings

from teky.apply.adapters import adapter_for
from teky.apply.browser import application_session, open_browser
from teky.config import Settings, get_settings
from teky.db.session import create_engine, create_sessionmaker
from teky.domain.state import InvalidTransition
from teky.http import create_http_client
from teky.ingest.gmail import GmailAuthError
from teky.ingest.service import open_gmail
from teky.ingest.tokens import TokenStoreError
from teky.llm import AnthropicLLM
from teky.logging import configure_logging
from teky.preferences import PreferencesError, load_preferences
from teky.resume.models import load_master
from teky.services import applying, notifications
from teky.services.applying import OpenWorkspace, WrongChannel
from teky.services.ingestion import IngestionReport, RunStatus, record_run, run_ingestion
from teky.services.notifications import has_due, open_notifier, schedule_digest
from teky.services.tailoring import tailor_application
from teky.worker.queue import enqueue_prepare, enqueue_submit

log = structlog.get_logger()


async def ping(ctx: dict[str, Any]) -> str:
    return "pong"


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
async def _browsing(settings: Settings) -> AsyncIterator[OpenWorkspace]:
    # A browser per task, with a context of its own per application inside it.
    async with open_browser(settings) as browser:
        yield lambda app_id: application_session(browser, settings.artifacts_dir, app_id)


async def prepare_application(ctx: dict[str, Any], application_id: str) -> str | None:
    settings = ctx["settings"]
    try:
        async with _browsing(settings) as open_workspace:
            form = await applying.prepare_application(
                ctx["sessionmaker"],
                uuid.UUID(application_id),
                settings=settings,
                master=ctx["master"],
                llm=ctx["llm"],
                open_workspace=open_workspace,
                adapter_for=adapter_for,
            )
    except (InvalidTransition, WrongChannel) as exc:
        log.info("worker.prepare_skipped", application_id=application_id, reason=str(exc))
        return None
    return str(form.id) if form else None


async def submit_application(ctx: dict[str, Any], application_id: str) -> str:
    settings = ctx["settings"]
    try:
        # Reread every run, like ingest, so a changed daily cap applies right away.
        prefs = load_preferences(settings.preferences_path)
    except PreferencesError as exc:
        log.error("worker.submit_not_configured", error=str(exc))
        return "not_configured"
    async with _browsing(settings) as open_workspace:
        outcome = await applying.submit_application(
            ctx["sessionmaker"],
            uuid.UUID(application_id),
            settings=settings,
            prefs=prefs,
            open_workspace=open_workspace,
            adapter_for=adapter_for,
        )
    log.info("worker.submit", application_id=application_id, outcome=outcome)
    return outcome.value


async def sweep_applications(ctx: dict[str, Any]) -> dict[str, int]:
    """Queue what a lost enqueue (or yesterday's cap) left waiting, and hand submits a dead
    worker left in flight to a person."""
    settings = ctx["settings"]
    queue = ctx["redis"]
    counts = {"prepare": 0, "submit": 0}
    async with ctx["sessionmaker"]() as session, session.begin():
        counts["recovered"] = len(await applying.recover_stuck_submits(session, settings=settings))
    async with ctx["sessionmaker"]() as session:
        to_prepare = await applying.due_for_prepare(session)
        try:
            prefs = load_preferences(settings.preferences_path)
            to_submit = await applying.due_for_submit(session, prefs=prefs)
        except PreferencesError:
            to_submit = []
    for app_id in to_prepare:
        counts["prepare"] += await enqueue_prepare(queue, app_id)
    for app_id in to_submit:
        counts["submit"] += await enqueue_submit(queue, app_id)
    return counts


async def dispatch_notifications(ctx: dict[str, Any]) -> dict[str, int]:
    sessionmaker = ctx["sessionmaker"]
    settings = ctx["settings"]
    async with sessionmaker() as session:
        if not await has_due(session):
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


async def ingest(ctx: dict[str, Any]) -> dict[str, Any]:
    await asyncio.sleep(random.uniform(0, ctx["settings"].ingest_jitter_seconds))
    return await ingest_now(ctx)


async def ingest_now(ctx: dict[str, Any]) -> dict[str, Any]:
    settings = ctx["settings"]
    sessionmaker = ctx["sessionmaker"]
    try:
        # Reread every run, so edits to the file apply without restarting the worker.
        prefs = load_preferences(settings.preferences_path)
        async with open_gmail(sessionmaker, settings) as gmail:
            report = await run_ingestion(
                sessionmaker,
                gmail,
                ctx["http"],
                llm=ctx["llm"],
                queue=ctx["redis"],
                settings=settings,
                prefs=prefs,
                master=ctx["master"],
            )
    except (PreferencesError, GmailAuthError, TokenStoreError) as exc:
        log.error("worker.ingest_not_configured", error=str(exc))
        report = IngestionReport(status=RunStatus.FAILED)
        report.add_error("setup", exc)
        await record_run(sessionmaker, report)
    return report.payload()


async def startup(ctx: dict[str, Any]) -> None:
    settings = get_settings()
    configure_logging(settings.log_level, settings.log_json)
    engine = create_engine(str(settings.database_url))
    ctx["settings"] = settings
    ctx["engine"] = engine
    ctx["sessionmaker"] = create_sessionmaker(engine)
    ctx["llm"] = AnthropicLLM(settings)
    ctx["master"] = load_master(settings.resume_path)
    # One client for the worker, so its per-host rate limits hold across every task.
    ctx["http"] = create_http_client(settings)
    log.info("worker.started", resume=str(settings.resume_path))


async def shutdown(ctx: dict[str, Any]) -> None:
    await ctx["http"].aclose()
    await ctx["engine"].dispose()


_settings = get_settings()
_INGEST_TIMEOUT = 1800
# Room past the deadline to launch and close the browser and record the outcome.
_APPLY_TIMEOUT = int(_settings.apply_deadline) + 120


class WorkerSettings:
    # The margin past the deadline leaves time to record the failure before arq cancels the job.
    functions: ClassVar = [
        ping,
        func(tailor, keep_result=0, timeout=_settings.tailor_deadline + 60),
        func(ingest_now, keep_result=0, timeout=_INGEST_TIMEOUT),
        func(prepare_application, keep_result=0, timeout=_APPLY_TIMEOUT),
        # One try: a rerun after a lost worker must not get near the submit button again.
        func(submit_application, keep_result=0, timeout=_APPLY_TIMEOUT, max_tries=1),
    ]
    cron_jobs: ClassVar = [
        cron(
            ingest,
            minute=set(range(0, 60, _settings.ingest_interval_minutes)),
            timeout=_INGEST_TIMEOUT + _settings.ingest_jitter_seconds,
        ),
        cron(sweep_applications, minute=set(range(0, 60, 10)), timeout=60),
        cron(dispatch_notifications, minute=None, timeout=300, max_tries=1),
        # Hourly, and the job itself checks for the digest hour in the preferences timezone.
        cron(daily_digest, minute=0, timeout=120),
    ]
    on_startup = startup
    on_shutdown = shutdown
    redis_settings = RedisSettings.from_dsn(str(_settings.redis_url))
