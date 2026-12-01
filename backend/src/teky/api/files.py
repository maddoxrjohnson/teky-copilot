from pathlib import Path

import anyio
from fastapi import HTTPException, status

from teky.config import Settings
from teky.services.artifact_paths import local_resume_pdf


async def artifact_file(settings: Settings, path: str | None, missing: str) -> Path:
    """A stored artifact path, checked to still be a file inside the artifacts directory.

    The paths come from the database, but a row written by a bug or a hand edit must not turn
    the API into a way to read any file the server can.
    """
    if path is not None:
        root = await anyio.Path(settings.artifacts_dir).resolve()
        resolved = await anyio.Path(local_resume_pdf(settings.artifacts_dir, path)).resolve()
        if resolved.is_relative_to(root) and await resolved.is_file():
            return Path(resolved)
    raise HTTPException(status.HTTP_404_NOT_FOUND, missing)
