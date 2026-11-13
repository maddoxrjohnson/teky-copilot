from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import structlog

from teky.config import Settings
from teky.db.locks import Lock, advisory_lock
from teky.ingest.gmail import GmailAuthError, GmailClient
from teky.ingest.service import open_gmail
from teky.ingest.tokens import TokenStoreError
from teky.preferences import Preferences, PreferencesError, load_preferences
from teky.resume.models import MasterResume, MasterResumeError, read_master

log = structlog.get_logger()


async def with_gmail[T](
    ctx: dict[str, Any], event: str, work: Callable[[GmailClient], Awaitable[T]]
) -> T | None:
    # None, logged as `event`, when Gmail can't be opened or stops answering part-way.
    try:
        async with open_gmail(ctx["sessionmaker"], ctx["settings"]) as gmail:
            return await work(gmail)
    except (GmailAuthError, TokenStoreError) as exc:
        log.error(event, error=str(exc))
        return None


def preferences(settings: Settings, event: str) -> Preferences | None:
    try:
        return load_preferences(settings.preferences_path)
    except PreferencesError as exc:
        log.error(event, error=str(exc))
        return None


def master_resume(settings: Settings, event: str) -> MasterResume | None:
    try:
        # Read for every job, so a resume saved while the worker runs is used by its next job.
        return read_master(settings.resume_path)
    except MasterResumeError as exc:
        log.error(event, path=str(settings.resume_path), error=str(exc))
        return None


def polling_prefs(settings: Settings, event: str) -> Preferences | None:
    # None when Teky shouldn't look for jobs itself: a demo, no preferences, or polling off.
    if settings.demo:
        return None
    prefs = preferences(settings, event)
    if prefs is None or not prefs.discovery.poll_boards:
        return None
    return prefs


def late_by(ctx: dict[str, Any], late_after: timedelta) -> timedelta | None:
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
async def scheduled_run(
    ctx: dict[str, Any], event: str, *, late_after: timedelta, key: Lock | None = None
) -> AsyncIterator[bool]:
    if (late := late_by(ctx, late_after)) is not None:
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
