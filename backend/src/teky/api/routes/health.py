from fastapi import APIRouter, Response, status
from sqlalchemy import text

from teky import __version__
from teky.api.deps import SessionDep
from teky.api.schemas.common import Health

router = APIRouter(tags=["health"])


@router.get("/health", responses={status.HTTP_503_SERVICE_UNAVAILABLE: {"model": Health}})
async def health(session: SessionDep, response: Response) -> Health:
    try:
        await session.execute(text("select 1"))
        db_ok = True
    except Exception:
        db_ok = False
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    return Health(status="ok" if db_ok else "degraded", version=__version__, database=db_ok)
