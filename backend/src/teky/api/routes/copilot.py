"""Endpoints for the Teky browser extension, plus the dashboard's side of it.

Everything except /pairings and /waiting needs the pairing token as a bearer token. Those two
are the dashboard's, and only answer requests from it.
"""

import uuid
from pathlib import Path
from typing import Annotated

import anyio
from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.responses import FileResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select

from teky.api.deps import LLMDep, SessionDep, SettingsDep
from teky.api.errors import get_or_404
from teky.api.schemas.common import ErrorBody
from teky.api.schemas.copilot import (
    AnswersOut,
    AnswersRequest,
    CopilotMe,
    FilledReport,
    LinkedInDraft,
    MatchOut,
    MatchRequest,
    OutreachContact,
    PairingCreate,
    PairingCreated,
    PairingOut,
    QueuedApplication,
    QueuedJob,
    SentOut,
    SubmittedOut,
)
from teky.apply.profile import ProfileError, load_profile
from teky.db.models import Application, CopilotPairing, OutreachDraft
from teky.domain.enums import EntityType
from teky.services import copilot
from teky.services.events import record_event

router = APIRouter(prefix="/copilot", tags=["copilot"])

_bearer = HTTPBearer(auto_error=False, description="The token from pairing the extension.")


async def current_pairing(
    session: SessionDep,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
) -> CopilotPairing:
    pairing = await copilot.authenticate(session, credentials.credentials) if credentials else None
    if pairing is None:
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED,
            "pair the extension from the Teky dashboard",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return pairing


PairingDep = Annotated[CopilotPairing, Depends(current_pairing)]


def from_dashboard(request: Request, settings: SettingsDep) -> None:
    # Browsers always send Origin on cross-site and extension requests, so another site or
    # extension can't mint a token or mark things submitted. Requiring JSON on writes forces a
    # CORS preflight, so a plain cross-site form post never reaches the handler either.
    origin = request.headers.get("origin")
    if origin is not None and origin != settings.web_origin:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "only the Teky dashboard can do this")
    content_type = request.headers.get("content-type", "").split(";")[0].strip().lower()
    if request.method == "POST" and content_type != "application/json":
        raise HTTPException(status.HTTP_415_UNSUPPORTED_MEDIA_TYPE, "send application/json")


dashboard = APIRouter(
    dependencies=[Depends(from_dashboard)],
    responses={
        status.HTTP_403_FORBIDDEN: {"model": ErrorBody},
        status.HTTP_415_UNSUPPORTED_MEDIA_TYPE: {"model": ErrorBody},
    },
)
extension = APIRouter(responses={status.HTTP_401_UNAUTHORIZED: {"model": ErrorBody}})


@dashboard.post("/pairings", status_code=status.HTTP_201_CREATED)
async def create_pairing(session: SessionDep, body: PairingCreate | None = None) -> PairingCreated:
    pairing, token = await copilot.create_pairing(session, body.label if body else None)
    return PairingCreated(
        id=pairing.id, token=token, label=pairing.label, created_at=pairing.created_at
    )


@dashboard.get("/pairings")
async def list_pairings(session: SessionDep) -> list[PairingOut]:
    rows = await session.scalars(
        select(CopilotPairing).order_by(CopilotPairing.created_at.desc(), CopilotPairing.id)
    )
    return [PairingOut.model_validate(row) for row in rows]


@dashboard.delete("/pairings/{pairing_id}", status_code=status.HTTP_204_NO_CONTENT)
async def revoke_pairing(session: SessionDep, pairing_id: uuid.UUID) -> Response:
    await copilot.revoke_pairing(session, await get_or_404(session, CopilotPairing, pairing_id))
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@extension.get("/me")
async def me(pairing: PairingDep) -> CopilotMe:
    return CopilotMe(pairing_id=pairing.id)


def _queued_out(item: copilot.Queued, pdf_url: str) -> QueuedApplication:
    job = item.job
    return QueuedApplication(
        application_id=item.app.id,
        job=QueuedJob(
            title=job.title,
            company=job.company.name,
            location=job.location,
            url=item.listing_url,
            platform=item.platform,
        ),
        resume_pdf_url=pdf_url if item.pdf_path else None,
        approved_at=item.approved_at,
    )


@extension.get("/queue")
async def queue(session: SessionDep, _: PairingDep) -> list[QueuedApplication]:
    return [
        _queued_out(item, f"/api/copilot/applications/{item.app.id}/resume.pdf")
        for item in await copilot.queued_applications(session)
    ]


@dashboard.get("/waiting")
async def waiting(session: SessionDep) -> list[QueuedApplication]:
    """The same queue for the dashboard, with its own link to each PDF."""
    return [
        _queued_out(item, f"/api/resume-versions/{item.app.resume_version_id}/pdf")
        for item in await copilot.queued_applications(session)
    ]


@dashboard.post("/waiting/{application_id}/submitted")
async def waiting_submitted(session: SessionDep, application_id: uuid.UUID) -> SubmittedOut:
    """The user says on the dashboard that they submitted it themself."""
    app = await get_or_404(session, Application, application_id)
    app = await copilot.confirm_submitted(session, app, pairing_id=None)
    return _submitted_out(app)


@extension.post("/match")
async def match(session: SessionDep, _: PairingDep, body: MatchRequest) -> MatchOut:
    """The queued application for the page the user is on: by the job id in its URL, or else by
    a close title and company."""
    found = copilot.match_listing(
        await copilot.queued_applications(session), body.url, body.title, body.company
    )
    if found is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no approved application matches this page")
    item, confidence = found
    return MatchOut(application_id=item.app.id, confidence=confidence)


@extension.post("/applications/{application_id}/answers")
async def answers(
    session: SessionDep,
    *,
    settings: SettingsDep,
    llm: LLMDep,
    pairing: PairingDep,
    application_id: uuid.UUID,
    body: AnswersRequest,
) -> AnswersOut:
    item = await copilot.queued_application(session, application_id)
    sheet = await copilot.answer_fields(
        session, item, body.fields, settings=settings, llm=llm, pairing_id=pairing.id
    )
    return AnswersOut(answers=sheet.answers, unanswered=sheet.unanswered)


@extension.get(
    "/applications/{application_id}/resume.pdf",
    response_class=FileResponse,
    responses={200: {"content": {"application/pdf": {}}}},
)
async def resume_pdf(
    session: SessionDep, settings: SettingsDep, _: PairingDep, application_id: uuid.UUID
) -> FileResponse:
    item = await copilot.queued_application(session, application_id)
    if item.pdf_path is None or not await anyio.Path(item.pdf_path).is_file():
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"application {application_id} has no PDF")
    try:
        filename = f"{load_profile(settings.profile_path).full_name} Resume.pdf"
    except ProfileError:
        filename = Path(item.pdf_path).name
    return FileResponse(item.pdf_path, media_type="application/pdf", filename=filename)


@extension.post("/applications/{application_id}/filled", status_code=status.HTTP_204_NO_CONTENT)
async def filled(
    session: SessionDep, pairing: PairingDep, application_id: uuid.UUID, body: FilledReport
) -> Response:
    item = await copilot.queued_application(session, application_id)
    record_event(
        session,
        EntityType.APPLICATION,
        item.app.id,
        "copilot_filled",
        body.model_dump() | {"pairing_id": str(pairing.id)},
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@extension.post("/applications/{application_id}/submitted")
async def submitted(
    session: SessionDep, pairing: PairingDep, application_id: uuid.UUID
) -> SubmittedOut:
    """The user clicked submit on the form themself."""
    app = await get_or_404(session, Application, application_id)
    app = await copilot.confirm_submitted(session, app, pairing_id=pairing.id)
    return _submitted_out(app)


def _submitted_out(app: Application) -> SubmittedOut:
    return SubmittedOut(
        application_id=app.id,
        status=app.status,
        submitted_at=app.submitted_at,
        applied_at=app.applied_at,
    )


def _draft_out(draft: OutreachDraft) -> LinkedInDraft:
    contact = draft.contact
    return LinkedInDraft(
        draft_id=draft.id,
        contact=OutreachContact(
            name=contact.full_name,
            title=contact.title,
            company=contact.company.name,
            profile_url=contact.linkedin_url,
        ),
        body=draft.body,
        note_fits=len(draft.body) <= copilot.NOTE_LIMIT,
    )


@extension.get("/outreach/linkedin")
async def linkedin_outreach(session: SessionDep, _: PairingDep) -> list[LinkedInDraft]:
    return [_draft_out(draft) for draft in await copilot.linkedin_drafts(session)]


@extension.post("/outreach/{draft_id}/inserted", status_code=status.HTTP_204_NO_CONTENT)
async def inserted(session: SessionDep, pairing: PairingDep, draft_id: uuid.UUID) -> Response:
    draft = await copilot.linkedin_draft(session, draft_id)
    record_event(
        session, EntityType.OUTREACH, draft.id, "copilot_inserted", {"pairing_id": str(pairing.id)}
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@extension.post("/outreach/{draft_id}/sent")
async def sent(session: SessionDep, pairing: PairingDep, draft_id: uuid.UUID) -> SentOut:
    """The user clicked send on LinkedIn themself."""
    draft = await get_or_404(session, OutreachDraft, draft_id)
    draft = await copilot.confirm_sent(session, draft, pairing_id=pairing.id)
    return SentOut(draft_id=draft.id, status=draft.status, sent_at=draft.sent_at)


router.include_router(dashboard)
router.include_router(extension)
