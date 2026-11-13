from typing import Any

import structlog

from teky.resume.importer import read_upload

log = structlog.get_logger()


async def import_resume(ctx: dict[str, Any], sha256: str) -> str | None:
    status = await read_upload(ctx["llm"], ctx["settings"], sha256)
    if status is None:
        log.info("worker.import_resume_stale", sha256=sha256)
    else:
        log.info("worker.import_resume", sha256=sha256, status=status)
    return status
