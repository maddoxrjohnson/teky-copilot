import dataclasses
from typing import Any, ClassVar

import structlog
from arq import cron, func
from arq.connections import RedisSettings
from arq.cron import CronJob
from arq.worker import Function
from prometheus_client import start_http_server

from teky.config import Settings, get_settings
from teky.db.session import create_engine, create_sessionmaker
from teky.http import create_http_client
from teky.llm.factory import create_llm
from teky.logging import configure_logging
from teky.observability.tracing import configure_tracing, instrument_engine, traced_task
from teky.resume.importer import IMPORT_JOB_TIMEOUT
from teky.worker.applications import (
    PREPARE_MAX_TRIES,
    confirm_applications,
    handoff_application,
    import_outside_applications,
    prepare_application,
    submit_application,
    sweep_applications,
    tailor,
)
from teky.worker.discovery import (
    FEED_TIMEOUT,
    POLL_TIMEOUT,
    SEARCH_TIMEOUT,
    ingest,
    ingest_now,
    poll_adzuna,
    poll_boards,
    poll_feeds,
    rescore_job,
    search_boards,
)
from teky.worker.notifications import daily_digest, dispatch_notifications, remind_gmail_expiry
from teky.worker.outreach import discover_contacts, send_outreach, suggest_outreach, track_outreach
from teky.worker.resume import import_resume

log = structlog.get_logger()


async def startup(ctx: dict[str, Any]) -> None:
    settings = get_settings()
    configure_logging(settings.log_level, settings.log_json)
    tracing = configure_tracing(settings, "teky-worker")
    _serve_metrics(settings)
    engine = create_engine(str(settings.database_url))
    instrument_engine(engine, tracing)
    ctx["settings"] = settings
    ctx["engine"] = engine
    ctx["sessionmaker"] = create_sessionmaker(engine)
    ctx["llm"] = create_llm(settings)
    # One client for the worker, so its per-host rate limits hold across every task.
    ctx["http"] = create_http_client(settings)
    log.info("worker.started", resume=str(settings.resume_path))


def _serve_metrics(settings: Settings) -> None:
    if not settings.worker_metrics_port:
        return
    try:
        start_http_server(settings.worker_metrics_port, settings.worker_metrics_host)
    except OSError as exc:
        # Most likely a second worker on the same machine; it runs fine without its own metrics.
        log.warning("worker.metrics_unavailable", port=settings.worker_metrics_port, error=str(exc))
    else:
        log.info("worker.metrics", port=settings.worker_metrics_port)


def _instrumented(jobs: list[Function | CronJob]) -> list[Any]:
    return [
        dataclasses.replace(job, coroutine=traced_task(job.name, job.coroutine)) for job in jobs
    ]


async def shutdown(ctx: dict[str, Any]) -> None:
    await ctx["http"].aclose()
    await ctx["engine"].dispose()


_settings = get_settings()
_INGEST_TIMEOUT = 1800
# Room past the deadline to launch and close the browser and record the outcome.
_APPLY_TIMEOUT = int(_settings.apply_deadline) + 120
_HANDOFF_TIMEOUT = 1800 + 300
# Every request is rate limited per host, and GitHub alone can take a request per user.
_DISCOVER_TIMEOUT = 900
_ADZUNA_TIMEOUT = 600


def _cron_jobs(settings: Settings) -> list[Any]:
    jobs: list[Function | CronJob] = [
        cron(
            ingest,
            minute=set(range(0, 60, settings.ingest_interval_minutes)),
            timeout=_INGEST_TIMEOUT + settings.ingest_jitter_seconds,
        ),
        cron(sweep_applications, minute=set(range(0, 60, 10)), timeout=60),
        cron(dispatch_notifications, minute=None, timeout=300, max_tries=1),
        # Hourly, and the job itself checks for the digest hour in the preferences timezone.
        cron(daily_digest, minute=0, timeout=120),
        # Hourly so the reminder lands about a day ahead; it still goes once per connection.
        cron(remind_gmail_expiry, minute=30, timeout=60),
        cron(confirm_applications, minute=set(range(4, 60, 10)), timeout=300, max_tries=1),
        cron(import_outside_applications, minute=17, timeout=600, max_tries=1),
        # One try: a run cut short resumes with the oldest boards next hour anyway.
        cron(poll_boards, minute=41, timeout=POLL_TIMEOUT, max_tries=1),
        # One try: the next hour reads on from the same cursor anyway.
        cron(poll_feeds, minute=53, timeout=FEED_TIMEOUT, max_tries=1),
        # One try, so a rerun never spends the Adzuna key's request allowance twice.
        cron(
            poll_adzuna,
            hour=set(range(0, 24, 2)),
            minute=23,
            timeout=_ADZUNA_TIMEOUT,
            max_tries=1,
        ),
        # Weekly, to stay inside the Brave key's monthly quota; one try for the same reason.
        cron(
            search_boards,
            weekday="mon",
            hour=6,
            minute=13,
            timeout=SEARCH_TIMEOUT,
            max_tries=1,
        ),
    ]
    if settings.outreach_enabled:
        jobs += [
            # One try, like submit: a rerun shouldn't get near Gmail's send button again.
            cron(send_outreach, minute=set(range(2, 60, 5)), timeout=300, max_tries=1),
            cron(track_outreach, minute=set(range(7, 60, 15)), timeout=900, max_tries=1),
        ]
    return _instrumented(jobs)


class WorkerSettings:
    # The margin past the deadline leaves time to record the failure before arq cancels the job.
    functions: ClassVar = _instrumented(
        [
            func(tailor, keep_result=0, timeout=_settings.tailor_deadline + 60),
            func(ingest_now, keep_result=0, timeout=_INGEST_TIMEOUT),
            func(rescore_job, keep_result=0, timeout=600),
            func(
                prepare_application,
                keep_result=0,
                timeout=_APPLY_TIMEOUT,
                max_tries=PREPARE_MAX_TRIES,
            ),
            # One try: a rerun after a lost worker must not get near the submit button again.
            func(submit_application, keep_result=0, timeout=_APPLY_TIMEOUT, max_tries=1),
            # Half an hour for the user to finish, and never rerun: they'd get a second window.
            func(handoff_application, keep_result=0, timeout=_HANDOFF_TIMEOUT, max_tries=1),
            func(discover_contacts, keep_result=0, timeout=_DISCOVER_TIMEOUT),
            # Discovery, then two drafts from the smart model.
            func(suggest_outreach, keep_result=0, timeout=_DISCOVER_TIMEOUT + 300),
            func(import_resume, keep_result=0, timeout=IMPORT_JOB_TIMEOUT),
        ]
    )
    cron_jobs: ClassVar = _cron_jobs(_settings)
    # Every function keeps no result, but a job that dies past its tries (a worker restarted
    # mid-run) falls back to this. A kept result blocks requeueing under the same job id, so a
    # button like "Finish in a window" would stay dead for the hour arq keeps it by default.
    keep_result = 0
    # On SIGTERM (an update's restart) a running prepare or submit gets to finish its form.
    # compose.prod.yaml's stop_grace_period must stay longer: raise it with TEKY_APPLY_DEADLINE.
    job_completion_wait = _APPLY_TIMEOUT + 30
    on_startup = startup
    on_shutdown = shutdown
    redis_settings = RedisSettings.from_dsn(str(_settings.redis_url))
