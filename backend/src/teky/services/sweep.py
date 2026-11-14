from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from teky.config import Settings
from teky.preferences import PreferencesError, load_preferences
from teky.queue import JobQueue, enqueue_prepare, enqueue_submit, enqueue_suggest_outreach
from teky.resume.models import MasterResumeError, read_master
from teky.services import applying, suggestions


async def sweep_applications(
    sessionmaker: async_sessionmaker[AsyncSession], queue: JobQueue, *, settings: Settings
) -> dict[str, int]:
    """Queue what a lost enqueue (or yesterday's cap) left waiting, hand submits a dead worker
    left in flight to a person, and suggest outreach for applications that just went in."""
    counts = {"prepare": 0, "submit": 0, "suggest": 0}
    async with sessionmaker() as session, session.begin():
        counts["recovered"] = len(await applying.recover_stuck_submits(session, settings=settings))
    async with sessionmaker() as session:
        to_prepare = await applying.due_for_prepare(session)
        try:
            prefs = load_preferences(settings.preferences_path)
        except PreferencesError:
            to_submit, to_suggest = [], []
        else:
            to_submit = await applying.due_for_submit(session, prefs=prefs)
            to_suggest = (
                await suggestions.due_for_suggestions(session)
                if settings.outreach_enabled
                and prefs.outreach.auto_suggest
                and _has_master(settings)
                else []
            )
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


def _has_master(settings: Settings) -> bool:
    # Suggesting needs the master, and an application is marked once its job is queued, so a
    # job that skipped for want of one would never be queued again.
    try:
        read_master(settings.resume_path)
    except MasterResumeError:
        return False
    return True
