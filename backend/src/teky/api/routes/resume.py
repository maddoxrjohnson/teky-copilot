import uuid

from fastapi import APIRouter
from fastapi.responses import FileResponse
from sqlalchemy import select

from teky.api.deps import MasterDep, SessionDep, SettingsDep
from teky.api.errors import get_or_404
from teky.api.files import artifact_file
from teky.api.pagination import Limit, Offset, paginate
from teky.api.schemas.common import Page
from teky.api.schemas.resume import ResumeVersionOut
from teky.db.models import Application, ResumeVersion
from teky.resume.models import MasterResume

router = APIRouter(tags=["resume"])


@router.get("/resume/master")
def get_master_resume(master: MasterDep) -> MasterResume:
    return master


@router.get("/resume-versions")
async def list_resume_versions(
    session: SessionDep,
    *,
    application_id: uuid.UUID | None = None,
    job_id: uuid.UUID | None = None,
    limit: Limit = 50,
    offset: Offset = 0,
) -> Page[ResumeVersionOut]:
    stmt = select(ResumeVersion).order_by(ResumeVersion.created_at.desc(), ResumeVersion.id)
    if application_id is not None:
        # An application is one per job, so its versions are the ones tailored for its job.
        app = await get_or_404(session, Application, application_id)
        stmt = stmt.where(ResumeVersion.job_id == app.job_id)
    if job_id is not None:
        stmt = stmt.where(ResumeVersion.job_id == job_id)
    return await paginate(session, stmt, ResumeVersionOut, limit, offset)


@router.get("/resume-versions/{version_id}")
async def get_resume_version(session: SessionDep, version_id: uuid.UUID) -> ResumeVersionOut:
    return ResumeVersionOut.model_validate(await get_or_404(session, ResumeVersion, version_id))


@router.get(
    "/resume-versions/{version_id}/pdf",
    response_class=FileResponse,
    responses={200: {"content": {"application/pdf": {}}}},
)
async def get_resume_pdf(
    session: SessionDep, settings: SettingsDep, version_id: uuid.UUID
) -> FileResponse:
    version = await get_or_404(session, ResumeVersion, version_id)
    missing = f"resume version {version_id} has no PDF"
    path = await artifact_file(settings, version.pdf_path, missing)
    return FileResponse(
        path,
        media_type="application/pdf",
        filename=f"resume-{version_id}.pdf",
        content_disposition_type="inline",
    )
