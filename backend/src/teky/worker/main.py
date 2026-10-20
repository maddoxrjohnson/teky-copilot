from typing import Any, ClassVar

import structlog
from arq.connections import RedisSettings

from teky.config import get_settings
from teky.logging import configure_logging

log = structlog.get_logger()


async def ping(ctx: dict[str, Any]) -> str:
    return "pong"


async def startup(ctx: dict[str, Any]) -> None:
    settings = get_settings()
    configure_logging(settings.log_level, settings.log_json)
    log.info("worker.started")


class WorkerSettings:
    functions: ClassVar = [ping]
    on_startup = startup
    redis_settings = RedisSettings.from_dsn(str(get_settings().redis_url))
