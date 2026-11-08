from pathlib import Path

from teky.config import Settings
from teky.worker import main


def test_boards_are_polled_hourly_at_minute_41() -> None:
    crons = {job.name: job for job in main.WorkerSettings.cron_jobs}
    poll = crons["cron:poll_boards"]
    assert poll.minute == 41
    assert poll.max_tries == 1
    assert poll.timeout_s == 900


async def test_polling_is_skipped_in_demo_mode(settings: Settings) -> None:
    # No session maker in the context: touching the database would fail.
    ctx = {"settings": settings.model_copy(update={"demo": True})}

    assert await main.poll_boards(ctx) == {}


async def test_polling_is_skipped_when_turned_off(settings: Settings, tmp_path: Path) -> None:
    prefs = tmp_path / "preferences.yaml"
    prefs.write_text("titles: [Analyst]\ndiscovery:\n  poll_boards: false\n")
    ctx = {"settings": settings.model_copy(update={"preferences_path": prefs})}

    assert await main.poll_boards(ctx) == {}
