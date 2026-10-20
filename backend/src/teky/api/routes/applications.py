import uuid

from fastapi import APIRouter, status
from sqlalchemy import select

from teky.api.deps import QueueDep, SessionDep
from teky.api.errors import Conflict, get_or_404
from teky.api.pagination import Limit, Offset, paginate
from teky.api.schemas.applications import ApplicationCreate, ApplicationOut, TailorQueued
from teky.api.schemas.common import Page
from teky.db.models import Application, Job
from teky.domain.applications import TAILORABLE, ApplicationStatus
from teky.services.workflow import create_application
from teky.worker.queue import enqueue_tailor

router = APIRouter(prefix="/applications", tags=["applications"])


@router.get("")
async def list_applications(
    session: SessionDep,
    status: ApplicationStatus | None = None,
    limit: Limit = 50,
    offset: Offset = 0,
) -> Page[ApplicationOut]:
    stmt = select(Application).order_by(Application.updated_at.desc(), Application.id)
    if status is not None:
        stmt = stmt.where(Application.status == status)
    return await paginate(session, stmt, ApplicationOut, limit, offset)


@router.get("/{application_id}")
async def get_application(session: SessionDep, application_id: uuid.UUID) -> ApplicationOut:
    return ApplicationOut.model_validate(await get_or_404(session, Application, application_id))


@router.post("", status_code=status.HTTP_201_CREATED)
async def post_application(session: SessionDep, body: ApplicationCreate) -> ApplicationOut:
    job = await get_or_404(session, Job, body.job_id)
    app = await create_application(session, job, body.channel)
    if app is None:
        raise Conflict(f"job {job.id} already has an application")
    return ApplicationOut.model_validate(app)


@router.post("/{application_id}/tailor", status_code=status.HTTP_202_ACCEPTED)
async def post_tailor(
    session: SessionDep, queue: QueueDep, application_id: uuid.UUID
) -> TailorQueued:
    app = await get_or_404(session, Application, application_id)
    if app.status not in TAILORABLE:
        raise Conflict(f"application {app.id} is {app.status}, which can't be tailored")
    queued = await enqueue_tailor(queue, app.id)
    return TailorQueued(application_id=app.id, queued=queued)
