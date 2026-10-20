import uuid

from fastapi import APIRouter, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from teky.api.deps import QueueDep, SessionDep
from teky.api.errors import Conflict, NotFound, get_or_404
from teky.api.pagination import Limit, Offset, paginate
from teky.api.schemas.applications import (
    ApplicationCreate,
    ApplicationExists,
    ApplicationOut,
    TailorQueued,
)
from teky.api.schemas.common import Page
from teky.db.models import Application, Job
from teky.domain.applications import TAILORABLE, ApplicationStatus
from teky.services.workflow import create_application
from teky.worker.queue import enqueue_tailor

router = APIRouter(prefix="/applications", tags=["applications"])

_WITH_JOB = selectinload(Application.job).selectinload(Job.company)


@router.get("")
async def list_applications(
    session: SessionDep,
    status: ApplicationStatus | None = None,
    limit: Limit = 50,
    offset: Offset = 0,
) -> Page[ApplicationOut]:
    stmt = (
        select(Application)
        .options(_WITH_JOB)
        .order_by(Application.updated_at.desc(), Application.id)
    )
    if status is not None:
        stmt = stmt.where(Application.status == status)
    return await paginate(session, stmt, ApplicationOut, limit, offset)


@router.get("/{application_id}")
async def get_application(session: SessionDep, application_id: uuid.UUID) -> ApplicationOut:
    return await _out(session, application_id)


@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    responses={status.HTTP_409_CONFLICT: {"model": ApplicationExists}},
)
async def post_application(session: SessionDep, body: ApplicationCreate) -> ApplicationOut:
    job = await get_or_404(session, Job, body.job_id)
    app = await create_application(session, job, body.channel)
    if app is None:
        existing = await session.scalar(select(Application.id).where(Application.job_id == job.id))
        raise Conflict(f"job {job.id} already has an application", application_id=existing)
    return await _out(session, app.id)


@router.post("/{application_id}/tailor", status_code=status.HTTP_202_ACCEPTED)
async def post_tailor(
    session: SessionDep, queue: QueueDep, application_id: uuid.UUID
) -> TailorQueued:
    app = await get_or_404(session, Application, application_id)
    if app.status not in TAILORABLE:
        raise Conflict(f"application {app.id} is {app.status}, which can't be tailored")
    queued = await enqueue_tailor(queue, app.id)
    return TailorQueued(application_id=app.id, queued=queued)


async def _out(session: AsyncSession, application_id: uuid.UUID) -> ApplicationOut:
    app = await session.scalar(
        select(Application).where(Application.id == application_id).options(_WITH_JOB)
    )
    if app is None:
        raise NotFound("Application", application_id)
    return ApplicationOut.model_validate(app)
