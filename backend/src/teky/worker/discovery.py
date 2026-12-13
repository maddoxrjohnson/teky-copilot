import asyncio
import random
import uuid
from contextlib import AsyncExitStack
from datetime import UTC, datetime, timedelta
from time import monotonic
from typing import Any

import structlog

from teky.config import secret_value
from teky.db.locks import Lock
from teky.ingest import adzuna
from teky.ingest.gmail import GmailAuthError
from teky.ingest.service import open_gmail
from teky.ingest.tokens import TokenStoreError
from teky.network.brave import brave_budget
from teky.preferences import PreferencesError, load_preferences
from teky.resume.models import MasterResumeError, read_master
from teky.services import board_polling, feed_ingest, watchlist
from teky.services.ingestion import (
    IngestionReport,
    RunStatus,
    record_run,
    rescore_described,
    run_ingestion,
)
from teky.worker.base import (
    master_resume,
    polling_prefs,
    preferences,
    scheduled_run,
)

log = structlog.get_logger()

POLL_TIMEOUT = 900
# Two files of about 13 MB each, then a triage call and a board check per new job.
FEED_TIMEOUT = 600
# Every new board a search turns up is probed, at the polite request rate.
SEARCH_TIMEOUT = 1800


async def ingest(ctx: dict[str, Any]) -> dict[str, Any]:
    settings = ctx["settings"]
    late_after = timedelta(minutes=settings.ingest_interval_minutes)
    async with scheduled_run(ctx, "worker.ingest_skipped", late_after=late_after) as running:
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
        master = read_master(settings.resume_path)
        async with AsyncExitStack() as stack:
            gmail = None
            gmail_error: GmailAuthError | TokenStoreError | None = None
            # Alerts are all this run reads mail for, so with them off a lapsed Gmail is no
            # error. A demo still asks: being refused is what stops its run.
            if prefs.discovery.alert_emails or settings.demo:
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
                budget=brave_budget(ctx["redis"], settings),
                settings=settings,
                prefs=prefs,
                master=master,
                gmail_error=gmail_error,
            )
    except (PreferencesError, MasterResumeError, GmailAuthError, TokenStoreError) as exc:
        log.error("worker.ingest_not_configured", error=str(exc))
        report = IngestionReport(status=RunStatus.FAILED)
        report.add_error("setup", exc)
        await record_run(sessionmaker, report)
    return report.payload()


async def poll_boards(ctx: dict[str, Any]) -> dict[str, int]:
    settings = ctx["settings"]
    if (prefs := polling_prefs(settings, "worker.poll_not_configured")) is None:
        return {}
    async with scheduled_run(
        ctx, "worker.poll_boards_skipped", late_after=timedelta(minutes=30), key=Lock.POLL_BOARDS
    ) as running:
        if not running:
            return {"skipped": 1}
        # Stops starting boards early enough to finish the one under way before arq cancels it.
        deadline = monotonic() + POLL_TIMEOUT - 120
        results = await board_polling.poll_watched_boards(
            ctx["sessionmaker"], ctx["http"], ctx["llm"], settings, prefs, deadline=deadline
        )
    return {
        "boards": len(results),
        "failed": sum(r.error is not None for r in results),
        "new": sum(r.new for r in results),
        "closed": sum(r.closed for r in results),
    }


async def search_boards(ctx: dict[str, Any]) -> dict[str, int]:
    settings = ctx["settings"]
    if (prefs := polling_prefs(settings, "worker.board_search_not_configured")) is None:
        return {}
    if secret_value(settings.brave_api_key) is None:
        log.info("worker.board_search_no_key")
        return {}
    # Weekly, so slots can't pile up. Up to six days late it still runs, rather than
    # lose the week.
    async with scheduled_run(
        ctx, "worker.search_boards_skipped", late_after=timedelta(days=6)
    ) as running:
        if not running:
            return {"skipped": 1}
        # Stops early with a margin below the arq timeout, so what was found is still saved.
        deadline = monotonic() + SEARCH_TIMEOUT - 120
        return await watchlist.search_for_boards(
            ctx["sessionmaker"],
            ctx["http"],
            settings,
            prefs,
            budget=brave_budget(ctx["redis"], settings),
            deadline=deadline,
        )


async def poll_adzuna(ctx: dict[str, Any]) -> dict[str, int]:
    settings = ctx["settings"]
    if (prefs := polling_prefs(settings, "worker.adzuna_not_configured")) is None:
        return {}
    if settings.adzuna_app_id is None or secret_value(settings.adzuna_app_key) is None:
        log.info("worker.adzuna_no_key")
        return {}
    # New jobs wait unscored until the next ingest run, which links them to the company's ATS
    # and scores them like an alert's.
    async with scheduled_run(
        ctx, "worker.poll_adzuna_skipped", late_after=timedelta(minutes=30), key=Lock.POLL_ADZUNA
    ) as running:
        if not running:
            return {"skipped": 1}
        return await adzuna.ingest(ctx["sessionmaker"], ctx["http"], settings, prefs)


async def poll_feeds(ctx: dict[str, Any]) -> dict[str, int]:
    settings = ctx["settings"]
    if settings.demo:
        return {}
    prefs = preferences(settings, "worker.feeds_not_configured")
    if prefs is None or not prefs.discovery.feeds:
        return {}
    # New jobs wait unscored until the next ingest run, which links them to the company's ATS
    # and scores them like an alert's.
    async with scheduled_run(
        ctx, "worker.poll_feeds_skipped", late_after=timedelta(minutes=30), key=Lock.POLL_FEEDS
    ) as running:
        if not running:
            return {"skipped": 1}
        deadline = monotonic() + FEED_TIMEOUT - 120
        async with ctx["sessionmaker"]() as session:
            results = await feed_ingest.run_feeds(
                session,
                ctx["http"],
                ctx["llm"],
                settings,
                prefs,
                now=datetime.now(UTC),
                deadline=deadline,
            )
    return {
        "feeds": len(results),
        "failed": sum(r.error is not None for r in results),
        "new": sum(r.new for r in results),
    }


async def rescore_job(ctx: dict[str, Any], job_id: str) -> dict[str, Any]:
    settings = ctx["settings"]
    if (prefs := preferences(settings, "worker.rescore_not_configured")) is None:
        return {}
    if (master := master_resume(settings, "worker.rescore_no_master")) is None:
        return {}
    report = await rescore_described(
        ctx["sessionmaker"],
        uuid.UUID(job_id),
        ctx["http"],
        llm=ctx["llm"],
        queue=ctx["redis"],
        budget=brave_budget(ctx["redis"], settings),
        settings=settings,
        prefs=prefs,
        master=master,
    )
    return report.payload()
