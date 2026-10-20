import uuid

import anyio
from fastapi import APIRouter, HTTPException, status
from fastapi.responses import FileResponse

from teky.api.deps import SessionDep, SettingsDep
from teky.api.errors import get_or_404
from teky.api.schemas.resume import ResumeVersionOut
from teky.db.models import ResumeVersion
from teky.resume.models import MasterResume, load_master

router = APIRouter(tags=["resume"])


@router.get("/resume/master")
def get_master_resume(settings: SettingsDep) -> MasterResume:
    if not settings.resume_path.is_file():
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no master resume; see resume/example.yaml")
    return load_master(settings.resume_path)


@router.get("/resume-versions/{version_id}")
async def get_resume_version(session: SessionDep, version_id: uuid.UUID) -> ResumeVersionOut:
    return ResumeVersionOut.model_validate(await get_or_404(session, ResumeVersion, version_id))


@router.get(
    "/resume-versions/{version_id}/pdf",
    response_class=FileResponse,
    responses={200: {"content": {"application/pdf": {}}}},
)
async def get_resume_pdf(session: SessionDep, version_id: uuid.UUID) -> FileResponse:
    version = await get_or_404(session, ResumeVersion, version_id)
    if version.pdf_path is None or not await anyio.Path(version.pdf_path).is_file():
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"resume version {version_id} has no PDF")
    return FileResponse(
        version.pdf_path,
        media_type="application/pdf",
        filename=f"resume-{version_id}.pdf",
        content_disposition_type="inline",
    )
