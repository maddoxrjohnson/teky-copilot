from collections.abc import Awaitable, Callable

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from teky.config import Settings
from teky.llm.base import LLM
from teky.preferences import Preferences
from teky.resume.models import MasterResume
from teky.services.outreach.base import OutreachMail
from teky.services.outreach.check_ins import draft_due_check_ins
from teky.services.outreach.follow_ups import draft_due_follow_ups
from teky.services.outreach.replies import TrackReport, track_replies
from teky.services.outreach.scheduling import schedule_approved
from teky.services.outreach.sending import recover_stuck_sends

type ReadMail = Callable[[OutreachMail], Awaitable[TrackReport]]
# Runs the read against the mailbox, or gives None when the mailbox can't be read.
type WithMail = Callable[[ReadMail], Awaitable[TrackReport | None]]


async def run_tracking(
    sessionmaker: async_sessionmaker[AsyncSession],
    *,
    with_mail: WithMail,
    llm: LLM,
    master: MasterResume,
    settings: Settings,
    prefs: Preferences,
) -> dict[str, int]:
    async with sessionmaker() as session, session.begin():
        counts = {"recovered": len(await recover_stuck_sends(session))}
    async with sessionmaker() as session, session.begin():
        counts["scheduled"] = len(await schedule_approved(session, prefs=prefs))
    check_ins = await draft_due_check_ins(
        sessionmaker, llm=llm, master=master, settings=settings, prefs=prefs
    )
    counts["check_ins"] = len(check_ins)
    report = await with_mail(lambda mail: track_replies(sessionmaker, mail))
    if report is None:
        return counts
    counts |= {"checked": report.checked, "replied": len(report.replied)}
    counts["bounced"] = len(report.bounced)
    follow_ups = await draft_due_follow_ups(
        sessionmaker, llm=llm, master=master, settings=settings, prefs=prefs
    )
    counts["follow_ups"] = len(follow_ups)
    return counts
