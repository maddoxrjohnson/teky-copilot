import random
import uuid
from collections import defaultdict
from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

import structlog
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from teky.db.locks import Lock
from teky.db.models import OutreachDraft
from teky.domain.clock import day_start
from teky.domain.enums import EntityType, OutreachChannel
from teky.domain.outreach import OutreachStatus
from teky.network.schedule import NoSlot, next_slot
from teky.preferences import Preferences
from teky.services.events import record_event
from teky.services.outreach.base import OutreachError, _local_day
from teky.services.workflow import transition_outreach

log = structlog.get_logger()

# Sends already planned or made; each holds a slot of its day's cap.
_BOOKED = (
    OutreachStatus.SCHEDULED,
    OutreachStatus.SENDING,
    OutreachStatus.SENT,
    OutreachStatus.REPLIED,
    OutreachStatus.BOUNCED,
    OutreachStatus.FAILED,
)


async def _booked(
    session: AsyncSession, zone: ZoneInfo, now: datetime, *, excluding: uuid.UUID | None = None
) -> dict[date, list[datetime]]:
    when = func.coalesce(OutreachDraft.send_claimed_at, OutreachDraft.scheduled_for)
    stmt = select(when).where(
        OutreachDraft.channel == OutreachChannel.EMAIL,
        OutreachDraft.status.in_(_BOOKED),
        when >= day_start(now, zone),
    )
    if excluding is not None:
        stmt = stmt.where(OutreachDraft.id != excluding)
    booked: dict[date, list[datetime]] = defaultdict(list)
    for moment in await session.scalars(stmt):
        booked[_local_day(moment, zone)].append(moment)
    return booked


async def _lock_slots(session: AsyncSession) -> None:
    # Serializes every count-then-book, so two approvals can't both take a day's last slot.
    await session.execute(select(func.pg_advisory_xact_lock(Lock.SEND_CAP)))


async def _slot(
    session: AsyncSession,
    draft: OutreachDraft,
    prefs: Preferences,
    now: datetime,
    rng: random.Random,
) -> datetime:
    booked = await _booked(session, prefs.zone, now, excluding=draft.id)
    return next_slot(
        now,
        zone=prefs.zone,
        hours=prefs.outreach,
        cap=prefs.daily_caps.outreach_per_day,
        booked=booked,
        rng=rng,
    )


async def schedule_email(
    session: AsyncSession,
    draft: OutreachDraft,
    *,
    prefs: Preferences,
    now: datetime | None = None,
    rng: random.Random | None = None,
) -> OutreachDraft:
    """Give an approved email its send time. A LinkedIn draft stays approved for the extension."""
    now = now or datetime.now(UTC)
    await _lock_slots(session)
    await session.refresh(draft, with_for_update=True)
    if draft.channel is not OutreachChannel.EMAIL or draft.status is not OutreachStatus.APPROVED:
        return draft
    try:
        draft.scheduled_for = await _slot(session, draft, prefs, now, rng or random.Random())
    except NoSlot as exc:
        raise OutreachError(str(exc)) from exc
    record_event(
        session,
        EntityType.OUTREACH,
        draft.id,
        "scheduled",
        {"scheduled_for": draft.scheduled_for.isoformat()},
    )
    return await transition_outreach(session, draft, OutreachStatus.SCHEDULED)


async def schedule_approved(
    session: AsyncSession, *, prefs: Preferences, now: datetime | None = None
) -> list[uuid.UUID]:
    """Approved emails left without a send time (the approval saw no preferences, say)."""
    ids = await session.scalars(
        select(OutreachDraft.id).where(
            OutreachDraft.channel == OutreachChannel.EMAIL,
            OutreachDraft.status == OutreachStatus.APPROVED,
        )
    )
    done = []
    for draft_id in list(ids):
        draft = await session.get_one(OutreachDraft, draft_id)
        try:
            await schedule_email(session, draft, prefs=prefs, now=now)
        except OutreachError as exc:
            log.warning("outreach.unschedulable", draft_id=str(draft_id), reason=str(exc))
            continue
        done.append(draft_id)
    return done
