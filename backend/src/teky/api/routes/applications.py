import asyncio
import uuid
from collections.abc import Sequence
from pathlib import Path
from typing import Literal

import structlog
from fastapi import APIRouter, status
from fastapi.responses import FileResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from teky.api.deps import QueueDep, SessionDep, SettingsDep
from teky.api.errors import Conflict, NotFound, get_or_404
from teky.api.files import artifact_file
from teky.api.pagination import Limit, Offset, paginate
from teky.api.schemas.applications import (
    AnswersPatch,
    ApplicationCreate,
    ApplicationExists,
    ApplicationOut,
    HandoffQueued,
    InterviewIn,
    OutcomePatch,
    PreparedField,
    PreparedFormOut,
    PrepareQueued,
    ResumeModeIn,
    ResumeModeSet,
    TailorQueued,
)
from teky.api.schemas.common import Page
from teky.apply import windows_chrome
from teky.apply.adapters.base import FieldFill
from teky.apply.answers.meaning import remember_barred
from teky.apply.answers.remember import remember_by_default
from teky.apply.profile import ProfileError, ProfileMissing, load_profile
from teky.config import Settings
from teky.db.models import Application, Job, PreparedForm, ResumeVersion, in_flight
from teky.domain.applications import TAILORABLE, WITH_A_PERSON, ApplicationStatus
from teky.domain.enums import ApplicationChannel, EntityType, ResumeMode
from teky.queue import enqueue_handoff, enqueue_prepare, enqueue_tailor
from teky.services.applying import (
    PREPARABLE,
    AnswerEdit,
    Blocker,
    StartSave,
    already_clicked,
    captcha_held,
    company_name,
    edit_answers,
    form_fields,
    form_sheet,
    get_prepared,
    missing_required,
    remove_drafted_letters,
    savable_starts,
)
from teky.services.applying.propagate import Propagated, propagate
from teky.services.copilot import NotQueued, in_chrome, send_to_chrome, take_back_from_chrome
from teky.services.descriptions import NeedsDescription
from teky.services.events import record_event
from teky.services.tailoring import effective_mode
from teky.services.workflow import (
    JobClosed,
    channel_for,
    create_application,
    fills_in_chrome_only,
    record_interview,
    record_outcome,
    transition_application,
)

log = structlog.get_logger()
router = APIRouter(prefix="/applications", tags=["applications"])

_WITH_JOB = selectinload(Application.job).selectinload(Job.company)


@router.get("")
async def list_applications(
    session: SessionDep,
    status: ApplicationStatus | None = None,
    practice: bool = False,
    limit: Limit = 50,
    offset: Offset = 0,
) -> Page[ApplicationOut]:
    """Real applications, or with `practice` only the practice runs."""
    stmt = (
        select(Application)
        .where(Application.practice.is_(practice))
        .options(_WITH_JOB)
        .order_by(Application.updated_at.desc(), Application.id)
    )
    if status is not None:
        stmt = stmt.where(Application.status == status)
    page = await paginate(session, stmt, ApplicationOut, limit, offset)
    sent = await in_chrome(session, [item.id for item in page.items])
    for item in page.items:
        item.sent_to_chrome = item.id in sent
        if item.applied_at is not None and item.submitted_at is None:
            item.captcha_held = await captcha_held(
                session, await session.get_one(Application, item.id)
            )
    return page


@router.get("/{application_id}")
async def get_application(session: SessionDep, application_id: uuid.UUID) -> ApplicationOut:
    return await _out(session, application_id)


@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    responses={status.HTTP_409_CONFLICT: {"model": ApplicationExists}},
)
async def post_application(
    session: SessionDep, queue: QueueDep, body: ApplicationCreate
) -> ApplicationOut:
    """The user asked for this one, so neither the fit score nor the daily cap holds it back,
    as with a job sent from the extension. Review still comes before anything is sent."""
    job = await get_or_404(session, Job, body.job_id)
    if job.closed_at is not None:
        raise JobClosed(job)
    if not job.has_description:
        raise NeedsDescription(job)
    await session.refresh(job, ["sources"])
    app = await create_application(session, job, channel_for(job))
    if app is None:
        existing = await session.scalar(
            select(Application.id).where(
                Application.job_id == job.id, in_flight(), Application.practice.is_(False)
            )
        )
        raise Conflict(f"job {job.id} already has an application", application_id=existing)
    reason = "created from the dashboard"
    if job.fit_score is not None:
        reason += f", fit score {job.fit_score:.2f}"
    await transition_application(
        session, app, ApplicationStatus.MATCHED, reason=reason, actor="human"
    )
    # The tailor job must find the application, so it's committed before queueing.
    await session.commit()
    try:
        await enqueue_tailor(queue, app.id)
    except Exception:
        # The application exists either way, and the next ingest run queues every matched one.
        log.exception("applications.tailor_not_queued", application_id=str(app.id))
    return await _out(session, app.id)


@router.post("/{application_id}/withdraw")
async def post_withdraw(session: SessionDep, application_id: uuid.UUID) -> ApplicationOut:
    """Take an application back. A withdrawn one never stops Teky applying to the role again."""
    app = await get_or_404(session, Application, application_id)
    await transition_application(session, app, ApplicationStatus.WITHDRAWN, actor="human")
    return await _out(session, app.id)


@router.post("/{application_id}/make-real")
async def post_make_real(session: SessionDep, application_id: uuid.UUID) -> ApplicationOut:
    """Turn a practice run into a real application, which review can then approve."""
    app = await get_or_404(session, Application, application_id)
    if app.practice:
        app.practice = False
        record_event(session, EntityType.APPLICATION, app.id, "made_real", {})
        await session.flush()
    return await _out(session, app.id)


async def _refuse_closed(session: AsyncSession, app: Application) -> None:
    # A new resume for a posting that's gone would only spend model tokens.
    job = await session.get(Job, app.job_id)
    if job is not None and job.closed_at is not None:
        raise JobClosed(job)


@router.post("/{application_id}/tailor", status_code=status.HTTP_202_ACCEPTED)
async def post_tailor(
    session: SessionDep, queue: QueueDep, application_id: uuid.UUID
) -> TailorQueued:
    app = await get_or_404(session, Application, application_id)
    if app.status not in TAILORABLE:
        raise Conflict(f"application {app.id} is {app.status}, which can't be tailored")
    await _refuse_closed(session, app)
    queued = await enqueue_tailor(queue, app.id)
    return TailorQueued(application_id=app.id, queued=queued)


@router.put("/{application_id}/resume-mode")
async def put_resume_mode(
    session: SessionDep,
    queue: QueueDep,
    settings: SettingsDep,
    application_id: uuid.UUID,
    body: ResumeModeIn,
) -> ResumeModeSet:
    """Choose this application's resume: the uploaded PDF as it is, or one tailored to the job.
    When that changes the resume it gets, a new one is made, as with POST /tailor."""
    # The demo's resume folder is the real one, which may hold someone's upload.
    if settings.demo:
        raise Conflict("the demo can't save changes")
    app = await get_or_404(session, Application, application_id)
    if app.status not in TAILORABLE:
        raise Conflict(f"application {app.id} is {app.status}, so its resume can't change")
    await _refuse_closed(session, app)
    before = effective_mode(app, settings)
    app.resume_mode = body.mode
    after = effective_mode(app, settings)
    record_event(session, EntityType.APPLICATION, app.id, "resume_mode_set", {"mode": body.mode})
    attached = (
        await session.get(ResumeVersion, app.resume_version_id) if app.resume_version_id else None
    )
    # The preferences may have changed since the resume was made, so it's checked too.
    mismatched = attached is not None and attached.original != (after is ResumeMode.AS_IS)
    await session.flush()
    updated_at = app.updated_at
    # The tailor job must find the new mode, so it's committed before queueing.
    await session.commit()
    retailor = before is not after or mismatched or attached is None
    queued = await enqueue_tailor(queue, application_id) if retailor else False
    return ResumeModeSet(
        application_id=application_id,
        resume_mode=body.mode,
        effective_mode=after,
        queued=queued,
        updated_at=updated_at,
    )


async def _refuse_chrome_only(session: AsyncSession, app: Application) -> None:
    job = await session.get_one(Job, app.job_id)
    if fills_in_chrome_only(job.apply_url):
        raise Conflict(f"application {app.id} can only be filled in your own Chrome")


@router.post("/{application_id}/prepare", status_code=status.HTTP_202_ACCEPTED)
async def post_prepare(
    session: SessionDep, queue: QueueDep, application_id: uuid.UUID
) -> PrepareQueued:
    """Fill the form again, e.g. after editing profile.yaml; it isn't submitted."""
    app = await get_or_404(session, Application, application_id)
    if app.channel is not ApplicationChannel.ATS:
        raise Conflict(f"application {app.id} is a {app.channel} application, with no form here")
    await _refuse_chrome_only(session, app)
    if app.status not in PREPARABLE:
        raise Conflict(f"application {app.id} is {app.status}, which can't be prepared")
    queued = await enqueue_prepare(queue, app.id)
    return PrepareQueued(application_id=app.id, queued=queued)


@router.post("/{application_id}/handoff", status_code=status.HTTP_202_ACCEPTED)
async def post_handoff(
    session: SessionDep, queue: QueueDep, settings: SettingsDep, application_id: uuid.UUID
) -> HandoffQueued:
    """Open the reviewed form, filled in, in a window on the user's screen for them to finish."""
    app = await get_or_404(session, Application, application_id)
    if app.channel is not ApplicationChannel.ATS:
        raise Conflict(f"application {app.id} is a {app.channel} application, with no form here")
    await _refuse_chrome_only(session, app)
    if app.status not in WITH_A_PERSON or app.submitted_at is not None:
        raise Conflict(f"application {app.id} is {app.status}; only a stuck one is handed over")
    if (clicked := already_clicked(app)) and not await captcha_held(session, app):
        raise Conflict(clicked)
    if await get_prepared(session, app.id) is None:
        raise Conflict(f"application {app.id} has no prepared form yet")
    if not windows_chrome.can_open_window(settings):
        raise Conflict("Teky can't open a window on this machine's screen")
    queued = await enqueue_handoff(queue, app.id)
    return HandoffQueued(application_id=app.id, queued=queued)


@router.post("/{application_id}/chrome")
async def post_chrome(session: SessionDep, application_id: uuid.UUID) -> ApplicationOut:
    """Hand a stuck form to the Chrome extension, for the user to finish in their own browser
    where a site's CAPTCHA doesn't turn them away."""
    app = await get_or_404(session, Application, application_id)
    if (clicked := already_clicked(app)) and not await captcha_held(session, app):
        raise Conflict(clicked)
    try:
        await send_to_chrome(session, app)
    except NotQueued as exc:
        raise Conflict(str(exc)) from exc
    return await _out(session, app.id)


@router.delete("/{application_id}/chrome")
async def delete_chrome(session: SessionDep, application_id: uuid.UUID) -> ApplicationOut:
    """Take a form sent to the extension back, for Teky's window to try again."""
    app = await get_or_404(session, Application, application_id)
    try:
        await take_back_from_chrome(session, app)
    except NotQueued as exc:
        raise Conflict(str(exc)) from exc
    return await _out(session, app.id)


@router.post("/{application_id}/interviews")
async def post_interview(
    session: SessionDep, application_id: uuid.UUID, body: InterviewIn
) -> ApplicationOut:
    """Record a stage of interviewing (an online assessment, a phone screen...) by hand."""
    app = await get_or_404(session, Application, application_id)
    await record_interview(session, app, body.kind, note=body.note)
    return await _out(session, app.id)


@router.patch("/{application_id}/outcome")
async def patch_outcome(
    session: SessionDep, application_id: uuid.UUID, body: OutcomePatch
) -> ApplicationOut:
    """Record what the company came back with; only a submitted application has one."""
    app = await get_or_404(session, Application, application_id)
    await record_outcome(session, app, body.outcome, note=body.note)
    return await _out(session, app.id)


@router.get("/{application_id}/prepared")
async def get_prepared_form(
    session: SessionDep, settings: SettingsDep, application_id: uuid.UUID
) -> PreparedFormOut:
    form = await _prepared(session, application_id)
    return _prepared_out(form, *await _offers(session, settings, form))


@router.patch("/{application_id}/answers")
async def patch_answers(
    session: SessionDep, settings: SettingsDep, application_id: uuid.UUID, body: AnswersPatch
) -> PreparedFormOut:
    """Change answers before approval. A choice must be one of the field's options exactly, and
    a null value clears the answer. One marked to remember is saved to the profile too."""
    if settings.demo and any(e.remember or e.save_to_records for e in body.answers):
        raise Conflict("the demo can't save answers for next time")
    app = await get_or_404(session, Application, application_id)
    cleared: list[Path] = []
    starts: list[StartSave] = []
    # The demo refuses to remember, so it must not save a system field's first answer either.
    form = await edit_answers(
        session,
        app,
        body.answers,
        profile_path=None if settings.demo else settings.profile_path,
        resume_path=None if settings.demo else settings.resume_path,
        cleared_letters=cleared,
        saved_starts=starts,
    )
    out = _prepared_out(form, *await _offers(session, settings, form))
    out.propagated = await _propagate(session, settings, app, body.answers)
    out.to_records = starts
    if cleared:
        # Only once the edit is saved: if the commit fails, the form still holds the letter.
        await session.commit()
        await asyncio.to_thread(remove_drafted_letters, cleared, settings.artifacts_dir)
    return out


async def _propagate(
    session: AsyncSession, settings: Settings, app: Application, edits: Sequence[AnswerEdit]
) -> Propagated:
    if settings.demo:
        return Propagated()
    try:
        profile = await asyncio.to_thread(load_profile, settings.profile_path)
    except ProfileMissing:
        return Propagated()
    except ProfileError:
        # His edit still saves; copying it waits for a profile that loads.
        log.warning("answers.not_propagated", application_id=str(app.id), exc_info=True)
        return Propagated()
    result = Propagated()
    for edit in edits:
        if edit.value is not None:
            result += await propagate(
                session,
                app,
                edit.field_key,
                profile,
                settings.apply_min_confidence,
                by_meaning=settings.reuse_by_meaning,
            )
    return result


@router.get(
    "/{application_id}/screenshots/{which}",
    response_class=FileResponse,
    responses={200: {"content": {"image/png": {}}}},
)
async def get_screenshot(
    session: SessionDep,
    settings: SettingsDep,
    application_id: uuid.UUID,
    which: Literal["prepared", "final"],
) -> FileResponse:
    form = await _prepared(session, application_id)
    stored = form.screenshot_path if which == "prepared" else form.final_screenshot_path
    path = await artifact_file(settings, stored, f"no {which} screenshot")
    return FileResponse(path, media_type="image/png", content_disposition_type="inline")


async def _prepared(session: AsyncSession, application_id: uuid.UUID) -> PreparedForm:
    form = await get_prepared(session, application_id)
    if form is None:
        raise NotFound("PreparedForm", application_id)
    return form


async def _offers(
    session: AsyncSession, settings: Settings, form: PreparedForm
) -> tuple[set[str], set[str]]:
    """Keys of the fields review may offer to remember for every job, and to save to his records.
    The demo saves neither."""
    if settings.demo:
        return set(), set()
    fields = form_fields(form)
    company = await company_name(session, form.application_id)
    try:
        profile = await asyncio.to_thread(load_profile, settings.profile_path)
    except ProfileError:
        remembering = set()
    else:
        remembering = {f.key for f in fields if remember_barred(f, company, profile) is None}
    savable = await asyncio.to_thread(
        savable_starts,
        fields,
        form_sheet(form).answers,
        settings.profile_path,
        settings.resume_path,
    )
    return remembering, savable


def _prepared_out(form: PreparedForm, remembering: set[str], savable: set[str]) -> PreparedFormOut:
    fields = form_fields(form)
    sheet = form_sheet(form)
    return PreparedFormOut(
        application_id=form.application_id,
        adapter=form.adapter,
        form_url=form.form_url,
        prepared_at=form.prepared_at,
        edited_at=form.edited_at,
        fields=[
            PreparedField(
                **f.model_dump(),
                rememberable=f.key in remembering,
                remember_by_default=remember_by_default(f),
                savable_to_records=f.key in savable,
            )
            for f in fields
        ],
        answers=sheet.answers,
        unanswered=sheet.unanswered,
        blockers=[Blocker.model_validate(b) for b in form.blockers],
        fill_report=[FieldFill.model_validate(f) for f in form.fill_report],
        missing_required=missing_required(fields, sheet),
        has_screenshot=form.screenshot_path is not None,
        has_final_screenshot=form.final_screenshot_path is not None,
        confirmation_text=form.confirmation_text,
    )


async def _out(session: AsyncSession, application_id: uuid.UUID) -> ApplicationOut:
    app = await session.scalar(
        select(Application).where(Application.id == application_id).options(_WITH_JOB)
    )
    if app is None:
        raise NotFound("Application", application_id)
    out = ApplicationOut.model_validate(app)
    out.sent_to_chrome = app.id in await in_chrome(session, [app.id])
    out.captcha_held = await captcha_held(session, app)
    return out
