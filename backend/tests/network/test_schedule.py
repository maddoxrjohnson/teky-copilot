import random
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from teky.network.schedule import JITTER, MIN_GAP, NoSlot, add_business_days, next_slot
from teky.preferences import Outreach

NY = ZoneInfo("America/New_York")
HOURS = Outreach()


def local(*args: int) -> datetime:
    return datetime(*args, tzinfo=NY)  # type: ignore[misc]


def slot(
    now: datetime,
    *,
    cap: int = 5,
    booked: dict[date, list[datetime]] | None = None,
    seed: int = 1,
    hours: Outreach = HOURS,
) -> datetime:
    return next_slot(
        now, zone=NY, hours=hours, cap=cap, booked=booked or {}, rng=random.Random(seed)
    ).astimezone(NY)


def test_before_hours_the_slot_opens_at_the_start_of_the_day() -> None:
    # Tuesday 6am in New York.
    at = slot(local(2026, 10, 20, 6))
    assert local(2026, 10, 20, 9) <= at <= local(2026, 10, 20, 9) + JITTER


def test_during_hours_the_slot_is_soon_after_now() -> None:
    now = local(2026, 10, 20, 13, 30)
    at = slot(now)
    assert now < at <= now + timedelta(minutes=2) + JITTER


def test_the_jitter_stays_inside_its_bounds() -> None:
    opens = local(2026, 10, 20, 9)
    times = {slot(local(2026, 10, 20, 7), seed=seed) for seed in range(200)}
    assert all(opens <= t <= opens + JITTER for t in times)
    # Seeded, but not a fixed beat.
    assert len(times) > 150
    assert slot(local(2026, 10, 20, 7), seed=7) == slot(local(2026, 10, 20, 7), seed=7)


def test_the_jitter_never_runs_past_closing() -> None:
    now = local(2026, 10, 20, 16, 50)
    for seed in range(100):
        assert now < slot(now, seed=seed) < local(2026, 10, 20, 17)


def test_after_hours_on_friday_it_waits_for_monday() -> None:
    at = slot(local(2026, 10, 23, 17, 30))
    assert at.date() == date(2026, 10, 26)
    assert at.hour == 9


def test_weekends_are_skipped() -> None:
    assert slot(local(2026, 10, 24, 11)).date() == date(2026, 10, 26)


def test_a_full_day_rolls_over_to_the_next_weekday() -> None:
    friday = date(2026, 10, 23)
    booked = {friday: [local(2026, 10, 23, 9, 5), local(2026, 10, 23, 10)]}
    assert slot(local(2026, 10, 23, 8), cap=2, booked=booked).date() == date(2026, 10, 26)
    assert slot(local(2026, 10, 23, 8), cap=3, booked=booked).date() == friday


def test_sends_on_one_day_keep_apart() -> None:
    booked = {date(2026, 10, 20): [local(2026, 10, 20, 9, 5)]}
    at = slot(local(2026, 10, 20, 7), booked=booked)
    assert at >= local(2026, 10, 20, 9, 5) + MIN_GAP


def test_working_hours_follow_the_clock_across_daylight_saving() -> None:
    # New York leaves daylight time on 1 Nov 2026, so 9am moves from 13:00 to 14:00 UTC.
    before = slot(local(2026, 10, 30, 6), seed=0)
    after = slot(local(2026, 11, 2, 6), seed=0)
    assert before.astimezone(UTC).hour == 13
    assert after.astimezone(UTC).hour == 14
    assert (before.hour, after.hour) == (9, 9)


def test_custom_hours_are_respected() -> None:
    at = slot(local(2026, 10, 20, 12, 30), hours=Outreach(work_start_hour=7, work_end_hour=12))
    assert (at.date(), at.hour) == (date(2026, 10, 21), 7)


def test_a_zero_cap_has_no_slot() -> None:
    with pytest.raises(NoSlot):
        slot(local(2026, 10, 20, 7), cap=0)


def test_business_days_skip_weekends() -> None:
    thursday = local(2026, 10, 22, 10, 15)
    assert add_business_days(thursday, 5, NY) == local(2026, 10, 29, 10, 15)
    assert add_business_days(local(2026, 10, 23, 16), 1, NY) == local(2026, 10, 26, 16)
