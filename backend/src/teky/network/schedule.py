import random
from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from teky.preferences import Outreach

# Sends on one day keep at least this far apart, so a batch of approvals doesn't go out at once.
MIN_GAP = timedelta(minutes=12)
# How far past the earliest free moment a send may land.
JITTER = timedelta(minutes=40)
# Room to finish scheduling before the slot comes due.
LEAD = timedelta(minutes=2)
HORIZON_DAYS = 60


class NoSlot(Exception):
    pass


def _local(day: date, hour: int, zone: ZoneInfo) -> datetime:
    if hour == 24:
        return datetime.combine(day + timedelta(days=1), time(0), zone).astimezone(UTC)
    return datetime.combine(day, time(hour), zone).astimezone(UTC)


def is_workday(day: date) -> bool:
    return day.weekday() < 5


def next_slot(
    now: datetime,
    *,
    zone: ZoneInfo,
    hours: Outreach,
    cap: int,
    booked: Mapping[date, Sequence[datetime]],
    rng: random.Random,
) -> datetime:
    # `booked` holds the sends already planned or made, by local date.
    if cap <= 0:
        raise NoSlot("the daily outreach cap is 0")
    today = now.astimezone(zone).date()
    for offset in range(HORIZON_DAYS):
        day = today + timedelta(days=offset)
        taken = booked.get(day, ())
        if not is_workday(day) or len(taken) >= cap:
            continue
        opens = _local(day, hours.work_start_hour, zone)
        closes = _local(day, hours.work_end_hour, zone)
        earliest = max([opens, now + LEAD, *(t + MIN_GAP for t in taken)])
        if earliest >= closes:
            continue
        spread = min(JITTER, closes - earliest).total_seconds()
        return earliest + timedelta(seconds=rng.uniform(0, spread))
    raise NoSlot(f"no free send slot in the next {HORIZON_DAYS} days")


def add_business_days(start: datetime, days: int, zone: ZoneInfo) -> datetime:
    local = start.astimezone(zone)
    day = local.date()
    while days > 0:
        day += timedelta(days=1)
        if is_workday(day):
            days -= 1
    return datetime.combine(day, local.timetz().replace(tzinfo=None), zone).astimezone(UTC)


def in_hours(moment: datetime, *, zone: ZoneInfo, hours: Outreach) -> bool:
    local = moment.astimezone(zone)
    opens = _local(local.date(), hours.work_start_hour, zone)
    closes = _local(local.date(), hours.work_end_hour, zone)
    return is_workday(local.date()) and opens <= moment < closes
