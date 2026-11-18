"""Endpoints for the Teky browser extension, plus the dashboard's side of it.

Everything except /pairings and /waiting needs the pairing token as a bearer token. Those two
are the dashboard's, and only answer requests from it.
"""

import uuid
from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Response, status
from fastapi.responses import FileResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select

from teky.api.deps import HttpDep, LLMDep, QueueDep, SessionDep, SettingsDep
from teky.api.errors import get_or_404
from teky.api.files import artifact_file
from teky.api.schemas.common import ErrorBody
from teky.api.schemas.copilot import (
    AnswersOut,
    AnswersRequest,
    CopilotExtension,
    CopilotGmail,
    CopilotMe,
    DescriptionSaved,
    FilledReport,
    JobMatchOut,
    JobSent,
    LinkedInDraft,
    ListingDescription,
    MatchOut,
    MatchRequest,
    OutreachContact,
    PairingCreate,
    PairingCreated,
    PairingOut,
    QueuedApplication,
    QueuedJob,
    SentListing,
    SentOut,
    SubmittedOut,
)
from teky.apply.profile import ProfileError, load_profile
from teky.db.models import Application, CopilotPairing, Job, OutreachDraft
from teky.domain.enums import DescriptionSource, EntityType
from teky.queue import enqueue_rescore
from teky.services import copilot
from teky.services.descriptions import set_description
from teky.services.events import record_event
from teky.services.gmail_access import gmail_status
from teky.services.listings import Listing, SendOutcome, send_listing
from teky.services.notifications import gmail_connect_link

router = APIRouter(prefix="/copilot", tags=["copilot"])

_bearer = HTTPBearer(auto_error=False, description="The token from pairing the extension.")


async def current_pairing(
    session: SessionDep,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
    version: Annotated[
        str | None, Header(alias=copilot.VERSION_HEADER, include_in_schema=False)
    ] = None,
) -> CopilotPairing:
    pairing = (
        await copilot.authenticate(session, credentials.credentials, version)
        if credentials
        else None
    )
    if pairing is None:
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED,
            "pair the extension from the Teky dashboard",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return pairing


PairingDep = Annotated[CopilotPairing, Depends(current_pairing)]


# Only the dashboard's origin gets through to these; api.security.SameOrigin enforces it.
dashboard = APIRouter(
    responses={
        status.HTTP_403_FORBIDDEN: {"model": ErrorBody},
        status.HTTP_415_UNSUPPORTED_MEDIA_TYPE: {"model": ErrorBody},
    },
)
extension = APIRouter(responses={status.HTTP_401_UNAUTHORIZED: {"model": ErrorBody}})


@dashboard.post("/pairings", status_code=status.HTTP_201_CREATED)
async def create_pairing(
    session: SessionDep,
    settings: SettingsDep,
    response: Response,
    body: PairingCreate | None = None,
) -> PairingCreated:
    pairing, token = await copilot.create_pairing(session, body.label if body else None)
    # The token is shown once; no cache gets to keep a copy.
    response.headers["Cache-Control"] = "no-store"
    return PairingCreated(
        id=pairing.id,
        token=token,
        connection_code=copilot.connection_code(settings, token),
        label=pairing.label,
        created_at=pairing.created_at,
    )


@dashboard.get("/pairings")
async def list_pairings(session: SessionDep) -> list[PairingOut]:
    rows = await session.scalars(
        select(CopilotPairing).order_by(CopilotPairing.created_at.desc(), CopilotPairing.id)
    )
    return [PairingOut.model_validate(row) for row in rows]


@dashboard.get("/extension")
async def extension_release(settings: SettingsDep) -> CopilotExtension:
    """The newest extension version, so Settings can tell which paired browsers are behind."""
    return CopilotExtension(
        latest_version=copilot.latest_version(settings),
        download_url=copilot.download_url(settings),
    )


@dashboard.delete("/pairings/{pairing_id}", status_code=status.HTTP_204_NO_CONTENT)
async def revoke_pairing(session: SessionDep, pairing_id: uuid.UUID) -> Response:
    await copilot.revoke_pairing(session, await get_or_404(session, CopilotPairing, pairing_id))
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@extension.get("/me")
async def me(session: SessionDep, settings: SettingsDep, pairing: PairingDep) -> CopilotMe:
    now = datetime.now(UTC)
    status = await gmail_status(session, settings, now)
    return CopilotMe(
        pairing_id=pairing.id,
        gmail=CopilotGmail(
            connected=status.connected,
            expired=status.expired,
            expires_soon=status.expires_soon(now),
            connect_url=None if settings.demo else gmail_connect_link(settings),
        ),
        latest_version=copilot.latest_version(settings),
        download_url=copilot.download_url(settings),
    )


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


@extension.post("/jobs/match")
async def match_job(session: SessionDep, _: PairingDep, body: MatchRequest) -> JobMatchOut:
    """The job still waiting for a description that this page is the listing for: by the job id
    in its URL, or else by a close title and company."""
    found = await copilot.match_job(session, body.url, body.title, body.company)
    if found is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no job waiting for a description matches")
    job, confidence = found
    return JobMatchOut(
        job_id=job.id,
        title=job.title,
        company=job.company.name,
        fit_score=job.fit_score,
        confidence=confidence,
    )


@extension.post(
    "/jobs",
    responses={
        status.HTTP_404_NOT_FOUND: {"model": ErrorBody},
        status.HTTP_409_CONFLICT: {"model": ErrorBody},
    },
)
async def send_job(
    session: SessionDep, http: HttpDep, queue: QueueDep, pairing: PairingDep, body: SentListing
) -> JobSent:
    """The page the user sent with one click. A board's listing makes the job if Teky didn't
    have it, then asks for an application, whatever its fit score. The company's apply page for
    a job sent before ties that page to it, for Teky to look up its ATS listing by."""
    listing = Listing(
        url=body.url,
        title=body.title,
        company=body.company,
        location=body.location,
        text=body.text,
        apply=body.apply.kind if body.apply else None,
        apply_url=body.apply.url if body.apply else None,
        job_id=body.job_id,
        confirmed=body.confirmed,
    )
    sent = await send_listing(session, http, listing, pairing_id=pairing.id)
    job, application = sent.job, sent.application
    out = JobSent(
        outcome=sent.outcome,
        job_id=job.id,
        title=job.title,
        company=sent.company.name,
        fit_score=job.fit_score,
        confidence=sent.confidence,
        created=sent.created,
        description_saved=sent.description_saved,
        has_description=job.has_description,
        ats_linked=job.ats_job_id is not None,
        application_id=application.id if application else None,
        application_status=application.status if application else None,
        rescore_queued=False,
    )
    if sent.outcome is SendOutcome.CONFIRM:
        return out
    # The rescore must find what was just saved, so it's committed before queueing.
    await session.commit()
    out.rescore_queued = await enqueue_rescore(queue, job.id)
    return out


@extension.put("/jobs/{job_id}/description")
async def job_description(
    session: SessionDep,
    queue: QueueDep,
    pairing: PairingDep,
    job_id: uuid.UUID,
    body: ListingDescription,
) -> DescriptionSaved:
    """The description the user sent from the listing they have open, with one click."""
    job = await get_or_404(session, Job, job_id)
    extra = {"pairing_id": str(pairing.id), "page_url": body.page_url}
    # Only fills a gap; replacing a description is the dashboard's call.
    job = await set_description(
        session, job, body.text, DescriptionSource.EXTENSION, extra=extra, only_if_missing=True
    )
    chars = len(job.description or "")
    await session.commit()
    queued = await enqueue_rescore(queue, job_id)
    return DescriptionSaved(job_id=job_id, chars=chars, rescore_queued=queued)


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
    on_file = await copilot.form_on_file(session, application_id)
    # The smart model can take a while; no transaction or connection waits on it.
    await session.commit()
    result = await copilot.answer_fields(
        session,
        item,
        body.fields,
        settings=settings,
        llm=llm,
        pairing_id=pairing.id,
        on_file=on_file,
        page_url=body.page_url,
    )
    return AnswersOut(
        answers=result.sheet.answers,
        unanswered=result.sheet.unanswered,
        needs_review=result.needs_review,
        review_url=f"{settings.web_origin}/applications/{application_id}"
        if result.needs_review
        else None,
    )


@extension.get(
    "/applications/{application_id}/resume.pdf",
    response_class=FileResponse,
    responses={200: {"content": {"application/pdf": {}}}},
)
async def resume_pdf(
    session: SessionDep, settings: SettingsDep, _: PairingDep, application_id: uuid.UUID
) -> FileResponse:
    item = await copilot.queued_application(session, application_id)
    missing = f"application {application_id} has no PDF"
    path = await artifact_file(settings, item.pdf_path, missing)
    try:
        filename = f"{load_profile(settings.profile_path).full_name} Resume.pdf"
    except ProfileError:
        filename = path.name
    return FileResponse(path, media_type="application/pdf", filename=filename)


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
