import uuid
from typing import Any, ClassVar

import structlog
from arq import func
from arq.connections import RedisSettings

from teky.config import get_settings
from teky.db.session import create_engine, create_sessionmaker
from teky.llm import AnthropicLLM
from teky.logging import configure_logging
from teky.resume.models import load_master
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


async def startup(ctx: dict[str, Any]) -> None:
    settings = get_settings()
    configure_logging(settings.log_level, settings.log_json)
    engine = create_engine(str(settings.database_url))
    ctx["settings"] = settings
    ctx["engine"] = engine
    ctx["sessionmaker"] = create_sessionmaker(engine)
    ctx["llm"] = AnthropicLLM(settings)
    ctx["master"] = load_master(settings.resume_path)
    log.info("worker.started", resume=str(settings.resume_path))


async def shutdown(ctx: dict[str, Any]) -> None:
    await ctx["engine"].dispose()


_settings = get_settings()


class WorkerSettings:
    # The margin past the deadline leaves time to record the failure before arq cancels the job.
    functions: ClassVar = [
        ping,
        func(tailor, keep_result=0, timeout=_settings.tailor_deadline + 60),
    ]
    on_startup = startup
    on_shutdown = shutdown
    redis_settings = RedisSettings.from_dsn(str(_settings.redis_url))
