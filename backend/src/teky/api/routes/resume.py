import uuid
from datetime import UTC, datetime

from fastapi import APIRouter, HTTPException, Request, Response, status
from fastapi.responses import FileResponse
from sqlalchemy import select
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile
from starlette.types import Message

from teky.api.deps import MasterDep, QueueDep, SessionDep, SettingsDep
from teky.api.errors import Conflict, get_or_404
from teky.api.files import artifact_file
from teky.api.pagination import Limit, Offset, paginate
from teky.api.schemas.common import ErrorBody, Page
from teky.api.schemas.resume import ResumeImportOut, ResumeVersionOut
from teky.config import Settings
from teky.db.models import Application, ResumeVersion
from teky.queue import enqueue_import_resume
from teky.resume.importer import (
    MAX_UPLOAD_BYTES,
    UNQUEUED,
    UploadTooLarge,
    confirm_import,
    finish_import,
    read_import_state,
    shown_state,
    store_upload,
)
from teky.resume.models import MasterResume
from teky.storage.yaml_files import write_yaml

router = APIRouter(tags=["resume"])


@router.get("/resume/master")
def get_master_resume(master: MasterDep) -> MasterResume:
    return master


@router.put(
    "/resume/master",
    responses={
        status.HTTP_409_CONFLICT: {"model": ErrorBody},
        status.HTTP_500_INTERNAL_SERVER_ERROR: {"model": ErrorBody},
    },
)
def put_master_resume(
    settings: SettingsDep, master: MasterResume, reviewed_upload: datetime | None = None
) -> MasterResume:
    """`reviewed_upload` is the uploaded_at of the import this was saved from, if any."""
    _refuse_in_demo(settings)
    write_yaml(settings.resume_path, master)
    if reviewed_upload is not None:
        confirm_import(settings, reviewed_upload)
    return master


# Room for the multipart boundaries and headers around the file itself.
_FORM_OVERHEAD = 64 * 1024
_MAX_BODY = MAX_UPLOAD_BYTES + _FORM_OVERHEAD


@router.post(
    "/resume/upload",
    status_code=status.HTTP_202_ACCEPTED,
    responses={
        status.HTTP_409_CONFLICT: {"model": ErrorBody},
        status.HTTP_413_CONTENT_TOO_LARGE: {"model": ErrorBody},
        status.HTTP_422_UNPROCESSABLE_CONTENT: {"model": ErrorBody},
        status.HTTP_503_SERVICE_UNAVAILABLE: {"model": ErrorBody},
    },
    # Read by hand below, to stop a huge body early, so the form is described here.
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "multipart/form-data": {
                    "schema": {
                        "type": "object",
                        "required": ["file"],
                        "properties": {"file": {"type": "string", "format": "binary"}},
                    }
                }
            },
        }
    },
)
async def upload_resume(
    request: Request, settings: SettingsDep, queue: QueueDep, response: Response
) -> ResumeImportOut:
    _refuse_in_demo(settings)
    length = request.headers.get("content-length", "")
    if length.isdigit() and int(length) > _MAX_BODY:
        raise UploadTooLarge()
    data = await _read_file(request)
    # Replaces the previous upload only once this one has passed every check.
    state = await run_in_threadpool(store_upload, settings, data, datetime.now(UTC))
    try:
        await enqueue_import_resume(queue, state.sha256)
    except Exception as exc:
        # Otherwise the upload would read as "reading" with nothing ever reading it.
        await run_in_threadpool(finish_import, settings, state.sha256, {"error": UNQUEUED})
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, UNQUEUED) from exc
    response.headers["Cache-Control"] = "no-store"
    return ResumeImportOut.of(state)


async def _read_file(request: Request) -> bytes:
    received = 0

    # Counts what arrives, since Content-Length may be missing or wrong.
    async def receive() -> Message:
        nonlocal received
        message = await request.receive()
        received += len(message.get("body", b""))
        if received > _MAX_BODY:
            raise UploadTooLarge()
        return message

    async with Request(request.scope, receive).form(max_files=1, max_fields=0) as form:
        upload = form.get("file")
        if not isinstance(upload, UploadFile):
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_CONTENT, "send the PDF as the form field file"
            )
        return await upload.read(MAX_UPLOAD_BYTES + 1)


@router.get("/resume/import")
def get_resume_import(settings: SettingsDep, response: Response) -> ResumeImportOut:
    response.headers["Cache-Control"] = "no-store"
    # The demo's resume folder is the real one, which may hold someone's upload.
    if settings.demo:
        return ResumeImportOut.of(None)
    return ResumeImportOut.of(shown_state(read_import_state(settings), datetime.now(UTC)))


def _refuse_in_demo(settings: Settings) -> None:
    # The demo reads the repo's example files, which a save would overwrite.
    if settings.demo:
        raise Conflict("the demo can't save changes")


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
