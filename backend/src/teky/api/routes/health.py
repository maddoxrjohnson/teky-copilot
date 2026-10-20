from typing import Literal

from fastapi import APIRouter, Response, status
from pydantic import BaseModel
from sqlalchemy import text

from teky import __version__
from teky.api.deps import SessionDep

router = APIRouter(tags=["health"])


class Health(BaseModel):
    status: Literal["ok", "degraded"]
    version: str
    database: bool


@router.get("/health")
async def health(session: SessionDep, response: Response) -> Health:
    try:
        await session.execute(text("select 1"))
        db_ok = True
    except Exception:
        db_ok = False
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    return Health(status="ok" if db_ok else "degraded", version=__version__, database=db_ok)
