import uuid
from typing import Any

from fastapi import APIRouter, HTTPException, status
from sqlalchemy import Select, func, select

from teky.api.deps import HttpDep, SessionDep, SettingsDep
from teky.api.pagination import Limit, Offset
from teky.api.schemas.common import Page
from teky.api.schemas.watchlist import WatchlistAdd, WatchlistPatch, WatchlistRow
from teky.db.models import Company, Job
from teky.services.watchlist import watch_company

router = APIRouter(prefix="/watchlist", tags=["watchlist"])


def _rows() -> Select[Any]:
    open_jobs = (
        select(func.count())
        .where(Job.company_id == Company.id, Job.closed_at.is_(None))
        .scalar_subquery()
    )
    return select(Company, open_jobs.label("open_jobs"))


def _row(company: Company, open_jobs: int) -> WatchlistRow:
    return WatchlistRow(
        company_id=company.id,
        name=company.name,
        ats_provider=company.ats_provider,
        ats_slug=company.ats_slug,
        watched=company.watched,
        watch_source=company.watch_source,
        board_polled_at=company.board_polled_at,
        board_poll_error=company.board_poll_error,
        open_jobs=open_jobs,
    )


async def _row_for(session: SessionDep, company_id: uuid.UUID) -> WatchlistRow:
    found = (await session.execute(_rows().where(Company.id == company_id))).one()
    return _row(found[0], found[1])


@router.get("")
async def list_watchlist(
    session: SessionDep, limit: Limit = 50, offset: Offset = 0
) -> Page[WatchlistRow]:
    # Companies with a watch source were put on the list, by Teky or by hand; the rest only
    # came in through alert emails.
    stmt = _rows().where(Company.watch_source.is_not(None)).order_by(Company.normalized_name)
    total = await session.scalar(select(func.count()).select_from(stmt.order_by(None).subquery()))
    rows = await session.execute(stmt.limit(limit).offset(offset))
    return Page[WatchlistRow](
        items=[_row(company, count) for company, count in rows],
        total=total or 0,
        limit=limit,
        offset=offset,
    )


@router.post("")
async def add_company(
    body: WatchlistAdd, session: SessionDep, http: HttpDep, settings: SettingsDep
) -> WatchlistRow:
    company = await watch_company(
        session, http, settings, name=body.name, careers_url=body.careers_url
    )
    return await _row_for(session, company.id)


@router.patch("/{company_id}")
async def set_watched(
    company_id: uuid.UUID, body: WatchlistPatch, session: SessionDep
) -> WatchlistRow:
    company = await session.get(Company, company_id)
    if company is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no such company")
    company.watched = body.watched
    company.watch_source = "user"
    if body.watched:
        # Turned back on, so a board that was given up on gets its failures forgiven.
        company.board_poll_failures = 0
        company.board_poll_error = None
    await session.flush()
    return await _row_for(session, company.id)
