from typing import Annotated, Any

from fastapi import Query
from pydantic import BaseModel
from sqlalchemy import Select, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from teky.api.schemas.common import Page

Limit = Annotated[int, Query(ge=1, le=200)]
Offset = Annotated[int, Query(ge=0)]


async def paginate[S: BaseModel](
    session: AsyncSession, stmt: Select[Any], schema: type[S], limit: int, offset: int
) -> Page[S]:
    total = await session.scalar(select(func.count()).select_from(stmt.order_by(None).subquery()))
    rows = await session.scalars(stmt.limit(limit).offset(offset))
    return Page[S](
        items=[schema.model_validate(row) for row in rows],
        total=total or 0,
        limit=limit,
        offset=offset,
    )
