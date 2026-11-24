import uuid
from typing import Annotated, Literal

from fastapi import APIRouter, Query
from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from teky.api.deps import QueueDep, SessionDep
from teky.api.errors import NotFound, get_or_404
from teky.api.pagination import Limit, Offset, paginate
from teky.api.schemas.common import Page
from teky.api.schemas.jobs import (
    DescriptionIn,
    JobDetail,
    JobOut,
    RecheckQueued,
    RescoreQueued,
    RoleApplication,
)
from teky.db.models import Job
from teky.domain.enums import DescriptionSource
from teky.queue import enqueue_ingest_now, enqueue_rescore
from teky.services.descriptions import (
    described,
    recheck_waiting,
    rescore_open,
    set_description,
    waiting_for_description,
)
from teky.services.workflow import role_applications

router = APIRouter(prefix="/jobs", tags=["jobs"])


@router.get("")
async def list_jobs(
    session: SessionDep,
    *,
    status: Literal["open", "closed"] | None = None,
    company_id: uuid.UUID | None = None,
    min_fit_score: float | None = None,
    needs_description: bool | None = None,
    described_only: bool = False,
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
    if needs_description is not None:
        waiting = waiting_for_description()
        stmt = stmt.where(waiting if needs_description else ~waiting)
    if described_only:
        stmt = stmt.where(and_(described(), Job.fit_provisional.is_(False)))
    if q:
        stmt = stmt.where(Job.title.icontains(q, autoescape=True))
    return await paginate(session, stmt, JobOut, limit, offset)


@router.post("/recheck", status_code=202)
async def post_recheck(session: SessionDep, queue: QueueDep) -> RecheckQueued:
    """Look for every job still waiting for a description on its company's ATS again, now."""
    jobs, companies = await recheck_waiting(session)
    # The ingest run must find the reset rows, so they're committed before queueing.
    await session.commit()
    queued = await enqueue_ingest_now(queue) if jobs else False
    return RecheckQueued(jobs=jobs, companies=companies, queued=queued)


@router.post("/rescore", status_code=202)
async def post_rescore(session: SessionDep, queue: QueueDep) -> RescoreQueued:
    """Score the open jobs again, say after editing profile.yaml or preferences.yaml."""
    jobs = await rescore_open(session)
    await session.commit()
    queued = await enqueue_ingest_now(queue) if jobs else False
    return RescoreQueued(jobs=jobs, queued=queued)


@router.get("/{job_id}")
async def get_job(session: SessionDep, job_id: uuid.UUID) -> JobDetail:
    return await _detail(session, job_id)


@router.put("/{job_id}/description")
async def put_description(
    session: SessionDep, queue: QueueDep, job_id: uuid.UUID, body: DescriptionIn
) -> JobDetail:
    """Add the description an alert left out, pasted from the listing. The job is rescored with
    it and, if it clears the bar and the daily cap allows, becomes an application."""
    job = await get_or_404(session, Job, job_id)
    await set_description(session, job, body.text, DescriptionSource(body.source))
    detail = await _detail(session, job_id)
    # The rescore must find the description, so it's committed before queueing.
    await session.commit()
    await enqueue_rescore(queue, job_id)
    return detail


async def _detail(session: AsyncSession, job_id: uuid.UUID) -> JobDetail:
    job = await session.scalar(
        select(Job)
        .where(Job.id == job_id)
        .options(selectinload(Job.company), selectinload(Job.sources))
        .execution_options(populate_existing=True)
    )
    if job is None:
        raise NotFound("Job", job_id)
    detail = JobDetail.model_validate(job)
    applications = await role_applications(session, job.role_key)
    detail.previous_applications = [RoleApplication.model_validate(a) for a in applications]
    return detail
