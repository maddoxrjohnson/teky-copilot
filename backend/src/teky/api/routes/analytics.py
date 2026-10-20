from datetime import UTC, date, datetime, timedelta

from fastapi import APIRouter, HTTPException, status

from teky.api.deps import SessionDep
from teky.services.analytics import Analytics, build_analytics

router = APIRouter(prefix="/analytics", tags=["analytics"])

DEFAULT_DAYS = 90
MAX_DAYS = 3 * 366


@router.get("")
async def get_analytics(
    session: SessionDep, start: date | None = None, end: date | None = None
) -> Analytics:
    """The funnel, response rates and weekly activity from `start` through `end` (UTC days, both
    included). Defaults to the last 90 days."""
    end = end or datetime.now(UTC).date()
    start = start or end - timedelta(days=DEFAULT_DAYS - 1)
    if start > end:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "start is after end")
    if (end - start).days >= MAX_DAYS:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "range is over three years")
    return await build_analytics(session, start, end)
