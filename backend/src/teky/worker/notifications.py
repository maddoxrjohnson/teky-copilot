from datetime import timedelta
from typing import Any
from zoneinfo import ZoneInfo

from teky.preferences import PreferencesError, load_preferences
from teky.services import notifications
from teky.services.gmail_access import queue_expiry_reminder
from teky.services.notifications import batch_window, has_due, open_notifier, schedule_digest
from teky.worker.base import scheduled_run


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


async def remind_gmail_expiry(ctx: dict[str, Any]) -> bool:
    settings = ctx["settings"]
    if settings.demo:
        return False
    async with scheduled_run(
        ctx, "worker.remind_gmail_expiry_skipped", late_after=timedelta(minutes=60)
    ) as running:
        if not running:
            return False
        return await queue_expiry_reminder(ctx["sessionmaker"], settings=settings)
