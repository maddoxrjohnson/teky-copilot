from fastapi import APIRouter, status
from sqlalchemy import select

from teky.api.deps import QueueDep, SessionDep
from teky.api.pagination import Limit, Offset, paginate
from teky.api.schemas.common import Page
from teky.api.schemas.ingest import IngestQueued, IngestRunOut
from teky.db.models import Event
from teky.domain.enums import EntityType
from teky.worker.queue import enqueue_ingest_now

router = APIRouter(prefix="/ingest", tags=["ingest"])


@router.post("/run", status_code=status.HTTP_202_ACCEPTED)
async def post_run(queue: QueueDep) -> IngestQueued:
    return IngestQueued(queued=await enqueue_ingest_now(queue))


@router.get("/runs")
async def list_runs(
    session: SessionDep, limit: Limit = 20, offset: Offset = 0
) -> Page[IngestRunOut]:
    stmt = (
        select(Event)
        .where(Event.entity_type == EntityType.INGEST_RUN)
        .order_by(Event.created_at.desc(), Event.id.desc())
    )
    return await paginate(session, stmt, IngestRunOut, limit, offset)
