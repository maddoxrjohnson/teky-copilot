import asyncio
import random
import uuid
from typing import Any, ClassVar

import structlog
from arq import cron, func
from arq.connections import RedisSettings

from teky.config import get_settings
from teky.db.session import create_engine, create_sessionmaker
from teky.http import create_http_client
from teky.ingest.gmail import GmailAuthError
from teky.ingest.service import open_gmail
from teky.ingest.tokens import TokenStoreError
from teky.llm import AnthropicLLM
from teky.logging import configure_logging
from teky.preferences import PreferencesError, load_preferences
from teky.resume.models import load_master
from teky.services.ingestion import IngestionReport, RunStatus, record_run, run_ingestion
from teky.services.tailoring import tailor_application

log = structlog.get_logger()


async def ping(ctx: dict[str, Any]) -> str:
    return "pong"


async def tailor(ctx: dict[str, Any], application_id: str) -> str | None:
    version = await tailor_application(
        ctx["sessionmaker"],
        uuid.UUID(application_id),
        llm=ctx["llm"],
        master=ctx["master"],
        settings=ctx["settings"],
    )
    if version is None:
        log.warning("worker.tailor_failed", application_id=application_id)
        return None
    log.info("worker.tailored", application_id=application_id, resume_version_id=str(version.id))
    return str(version.id)


async def ingest(ctx: dict[str, Any]) -> dict[str, Any]:
    await asyncio.sleep(random.uniform(0, ctx["settings"].ingest_jitter_seconds))
    return await ingest_now(ctx)


async def ingest_now(ctx: dict[str, Any]) -> dict[str, Any]:
    settings = ctx["settings"]
    sessionmaker = ctx["sessionmaker"]
    try:
        # Reread every run, so edits to the file apply without restarting the worker.
        prefs = load_preferences(settings.preferences_path)
        async with open_gmail(sessionmaker, settings) as gmail:
            report = await run_ingestion(
                sessionmaker,
                gmail,
                ctx["http"],
                llm=ctx["llm"],
                queue=ctx["redis"],
                settings=settings,
                prefs=prefs,
                master=ctx["master"],
            )
    except (PreferencesError, GmailAuthError, TokenStoreError) as exc:
        log.error("worker.ingest_not_configured", error=str(exc))
        report = IngestionReport(status=RunStatus.FAILED)
        report.add_error("setup", exc)
        await record_run(sessionmaker, report)
    return report.payload()


async def startup(ctx: dict[str, Any]) -> None:
    settings = get_settings()
    configure_logging(settings.log_level, settings.log_json)
    engine = create_engine(str(settings.database_url))
    ctx["settings"] = settings
    ctx["engine"] = engine
    ctx["sessionmaker"] = create_sessionmaker(engine)
    ctx["llm"] = AnthropicLLM(settings)
    ctx["master"] = load_master(settings.resume_path)
    # One client for the worker, so its per-host rate limits hold across every task.
    ctx["http"] = create_http_client(settings)
    log.info("worker.started", resume=str(settings.resume_path))


async def shutdown(ctx: dict[str, Any]) -> None:
    await ctx["http"].aclose()
    await ctx["engine"].dispose()


_settings = get_settings()
_INGEST_TIMEOUT = 1800


class WorkerSettings:
    # The margin past the deadline leaves time to record the failure before arq cancels the job.
    functions: ClassVar = [
        ping,
        func(tailor, keep_result=0, timeout=_settings.tailor_deadline + 60),
        func(ingest_now, keep_result=0, timeout=_INGEST_TIMEOUT),
    ]
    cron_jobs: ClassVar = [
        cron(
            ingest,
            minute=set(range(0, 60, _settings.ingest_interval_minutes)),
            timeout=_INGEST_TIMEOUT + _settings.ingest_jitter_seconds,
        )
    ]
    on_startup = startup
    on_shutdown = shutdown
    redis_settings = RedisSettings.from_dsn(str(_settings.redis_url))
