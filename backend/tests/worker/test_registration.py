import inspect
import uuid

from teky import queue
from teky.config import Settings
from teky.worker.applications import PREPARE_MAX_TRIES
from teky.worker.main import WorkerSettings, _cron_jobs
from tests.fakes import FakeQueue


async def test_every_enqueued_name_is_a_worker_function_and_the_other_way_round() -> None:
    enqueuers = [
        f
        for name, f in inspect.getmembers(queue, inspect.iscoroutinefunction)
        if name.startswith("enqueue_")
    ]
    fake = FakeQueue()
    for enqueue in enqueuers:
        ids = [uuid.uuid4() for _ in list(inspect.signature(enqueue).parameters)[1:]]
        assert await enqueue(fake, *ids)

    sent = sorted(name for name, _ in fake.jobs.values())
    assert len(sent) == len(enqueuers)
    assert sent == sorted(f.name for f in WorkerSettings.functions)


def test_worker_functions_and_their_tries() -> None:
    # None is arq's default of five tries; one means a lost run is never started again.
    assert {f.name: f.max_tries for f in WorkerSettings.functions} == {
        "tailor": None,
        "ingest_now": None,
        "rescore_job": None,
        "prepare_application": PREPARE_MAX_TRIES,
        "submit_application": 1,
        "handoff_application": 1,
        "discover_contacts": None,
        "suggest_outreach": None,
        "import_resume": None,
    }
    assert {f.keep_result_s for f in WorkerSettings.functions} == {0}
    assert WorkerSettings.keep_result == 0


def test_cron_jobs_and_their_tries(settings: Settings) -> None:
    # Built from the test settings, not .env, which turns outreach off on a hosted checkout.
    jobs = _cron_jobs(settings.model_copy(update={"outreach_enabled": True}))
    assert {c.name: c.max_tries for c in jobs} == {
        "cron:ingest": 1,
        "cron:sweep_applications": 1,
        "cron:dispatch_notifications": 1,
        "cron:send_outreach": 1,
        "cron:track_outreach": 1,
        "cron:daily_digest": 1,
        "cron:remind_gmail_expiry": 1,
        "cron:confirm_applications": 1,
        "cron:import_outside_applications": 1,
        "cron:poll_boards": 1,
        "cron:poll_adzuna": 1,
        "cron:poll_feeds": 1,
        "cron:search_boards": 1,
    }
    assert len(jobs) == 13


def test_no_outreach_crons_when_outreach_is_off(settings: Settings) -> None:
    names = {c.name for c in _cron_jobs(settings.model_copy(update={"outreach_enabled": False}))}
    assert "cron:send_outreach" not in names
    assert "cron:track_outreach" not in names
    assert len(names) == 11
    # Still registered, so a suggestion queued before the switch runs out harmlessly.
    assert "suggest_outreach" in {f.name for f in WorkerSettings.functions}
