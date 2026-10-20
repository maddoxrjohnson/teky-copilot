import uuid
from typing import Annotated, Literal

from fastapi import APIRouter, Query
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from teky.api.deps import SessionDep
from teky.api.errors import NotFound
from teky.api.pagination import Limit, Offset, paginate
from teky.api.schemas.common import Page
from teky.api.schemas.jobs import JobDetail, JobOut
from teky.db.models import Job

router = APIRouter(prefix="/jobs", tags=["jobs"])


@router.get("")
async def list_jobs(
    session: SessionDep,
    *,
    status: Literal["open", "closed"] | None = None,
    company_id: uuid.UUID | None = None,
    min_fit_score: float | None = None,
    q: Annotated[str | None, Query(min_length=1, max_length=200)] = None,
    limit: Limit = 50,
    offset: Offset = 0,
) -> Page[JobOut]:
    stmt = (
        select(Job)
        .options(selectinload(Job.sources))
        .order_by(Job.fit_score.desc().nulls_last(), Job.posted_at.desc().nulls_last(), Job.id)
    )
    if status == "open":
        stmt = stmt.where(Job.closed_at.is_(None))
    elif status == "closed":
        stmt = stmt.where(Job.closed_at.is_not(None))
    if company_id is not None:
        stmt = stmt.where(Job.company_id == company_id)
    if min_fit_score is not None:
        stmt = stmt.where(Job.fit_score >= min_fit_score)
    if q:
        stmt = stmt.where(Job.title.icontains(q, autoescape=True))
    return await paginate(session, stmt, JobOut, limit, offset)


@router.get("/{job_id}")
async def get_job(session: SessionDep, job_id: uuid.UUID) -> JobDetail:
    job = await session.scalar(
        select(Job)
        .where(Job.id == job_id)
        .options(selectinload(Job.company), selectinload(Job.sources))
    )
    if job is None:
        raise NotFound("Job", job_id)
    return JobDetail.model_validate(job)
