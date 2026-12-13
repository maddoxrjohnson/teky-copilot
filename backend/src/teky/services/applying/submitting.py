import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import structlog
from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from teky.apply.adapters.base import (
    CAPTCHA_AFTER_SUBMIT,
    CODE_REQUESTED,
    SubmitResult,
)
from teky.apply.browser import PrivateRedirect, redirect_stop
from teky.apply.form import FormField
from teky.apply.sheet import AnswerSheet
from teky.config import Settings
from teky.db.locks import Lock
from teky.db.models import (
    Application,
    Event,
    PreparedForm,
    ReviewItem,
)
from teky.domain.applications import ApplicationStatus
from teky.domain.clock import day_start
from teky.domain.enums import ApplicationChannel, EntityType, ReviewKind, ReviewStatus
from teky.preferences import Preferences
from teky.services.applying.filling import SiteRefused, _job_mail, _open_target, mail_pushes_back
from teky.services.applying.prepared_forms import form_fields, form_sheet, get_prepared
from teky.services.applying.refilling import _refill
from teky.services.applying.target import _Target, _target
from teky.services.applying.types import (
    _CLOSE_GRACE_S,
    _STUCK_AFTER,
    DRY_RUN_REASON,
    AdapterFor,
    CodeSource,
    MailUnavailable,
    OpenWorkspace,
    SubmitOutcome,
    VerifySource,
    _Run,
    already_clicked,
)
from teky.services.events import record_event
from teky.services.workflow import transition_application

log = structlog.get_logger()


async def submitted_today(session: AsyncSession, zone: ZoneInfo, now: datetime) -> int:
    """Submit clicks since local midnight, confirmed or not, plus today's submits in flight,
    which may yet click."""
    start = day_start(now, zone)
    count = await session.scalar(
        select(func.count())
        .select_from(Application)
        .where(
            or_(
                Application.submitted_at >= start,
                Application.applied_at >= start,
                and_(
                    Application.status == ApplicationStatus.SUBMITTING,
                    Application.updated_at >= start,
                ),
            )
        )
    )
    return count or 0


async def _approved_in_review(session: AsyncSession, app: Application, form: PreparedForm) -> bool:
    item = await session.scalar(
        select(ReviewItem.id)
        .where(
            ReviewItem.subject_id == app.id,
            ReviewItem.status == ReviewStatus.APPROVED,
            ReviewItem.kind.in_([ReviewKind.APPLICATION, ReviewKind.NEEDS_HUMAN]),
            ReviewItem.resolved_at >= form.prepared_at,
        )
        .limit(1)
    )
    return item is not None


async def captcha_held(session: AsyncSession, app: Application) -> bool:
    """Whether the last submit click ended at a CAPTCHA with the form still on the page.

    That click isn't a sign the ATS took the application, so a person may finish it by hand,
    but Teky mustn't click again into the same CAPTCHA."""
    payload = await session.scalar(
        select(Event.payload)
        .where(
            Event.entity_type == EntityType.APPLICATION,
            Event.entity_id == app.id,
            Event.kind.in_(["submitted", "submit_unconfirmed"]),
        )
        .order_by(Event.id.desc())
        .limit(1)
    )
    return bool(
        payload
        and payload.get("blocker") == CAPTCHA_AFTER_SUBMIT
        and payload.get("form_held") is True
    )


async def _not_ready(session: AsyncSession, app: Application, form: PreparedForm) -> str | None:
    if await captcha_held(session, app):
        return (
            "a CAPTCHA held the form after Teky clicked submit, so Teky won't click it again; "
            "finish it yourself in a window or your Chrome"
        )
    if clicked := already_clicked(app):
        return clicked
    if form.resume_version_id != app.resume_version_id:
        return "the resume changed after the form was prepared; prepare it again"
    if not form.fields or not form.answers or any(b["reason"] == "page" for b in form.blockers):
        # What was approved then wasn't a filled-in form, so there's nothing reviewed to send.
        return (
            "the form wasn't filled in when it was prepared, so nothing reviewed would be sent; "
            "prepare it again"
        )
    if not await _approved_in_review(session, app, form):
        return "the prepared form was never approved in review"
    return None


async def _start_submit(
    session: AsyncSession,
    app: Application,
    *,
    prefs: Preferences,
    now: datetime,
) -> PreparedForm | SubmitOutcome | str:
    """Take a submit slot for the application and return its form, or the outcome when there's
    nothing to do, or why a person has to look first."""
    # Serializes every submit's count-then-claim, so two workers can't both take the last slot.
    await session.execute(select(func.pg_advisory_xact_lock(Lock.APPLY_DAILY_CAP)))
    await session.refresh(app, with_for_update=True)
    if (
        app.channel is not ApplicationChannel.ATS
        or app.status is not ApplicationStatus.APPROVED
        or app.practice
    ):
        return SubmitOutcome.SKIPPED
    form = await get_prepared(session, app.id)
    if form is None or (problem := await _not_ready(session, app, form)):
        return problem or "there is no prepared form to submit"
    if await submitted_today(session, prefs.zone, now) >= prefs.daily_caps.applications_per_day:
        return SubmitOutcome.CAPPED
    await transition_application(session, app, ApplicationStatus.SUBMITTING)
    return form


async def submit_application(
    sessionmaker: async_sessionmaker[AsyncSession],
    application_id: uuid.UUID,
    *,
    settings: Settings,
    prefs: Preferences,
    open_workspace: OpenWorkspace,
    adapter_for: AdapterFor,
    now: datetime | None = None,
    code_source: CodeSource | None = None,
    verify_source: VerifySource | None = None,
) -> SubmitOutcome:
    now = now or datetime.now(UTC)
    async with sessionmaker() as session, session.begin():
        app = await session.get_one(Application, application_id)
        form = await _start_submit(session, app, prefs=prefs, now=now)
        if isinstance(form, SubmitOutcome):
            log.info("apply.submit_skipped", application_id=str(app.id), outcome=form)
            return form
        if isinstance(form, str):
            # Approving a form a CAPTCHA still holds doesn't click again; it stays a Captcha.
            held = await captcha_held(session, app)
            to = ApplicationStatus.CAPTCHA if held else ApplicationStatus.NEEDS_HUMAN
            await transition_application(session, app, ApplicationStatus.SUBMITTING)
            await transition_application(session, app, to, reason=form)
            return SubmitOutcome.NEEDS_HUMAN
        fields = form_fields(form)
        sheet = form_sheet(form)
        target = await _target(session, app, settings)

    run = _Run(
        settings=settings,
        open_workspace=open_workspace,
        adapter_for=adapter_for,
        code_source=code_source,
        verify_source=verify_source,
    )
    try:
        # The window's exit runs the redirect check, so the result is recorded only after it:
        # the exit gets its own time past the deadline, and this backstop still stops it.
        async with (
            asyncio.timeout(settings.apply_deadline + _CLOSE_GRACE_S) as backstop,
            mail_pushes_back(backstop),
        ):
            return await _refill_and_submit(
                sessionmaker,
                application_id,
                target,
                fields,
                sheet,
                run=run,
            )
    except asyncio.CancelledError as exc:
        # The worker cancels a job past its timeout or on shutdown. Left in submitting, the
        # application would hold a slot of the daily cap and never reach a person.
        log.warning("apply.submit_cancelled", application_id=str(application_id))
        stop = redirect_stop(exc)
        reason = str(stop) if stop else "it was cancelled"
        await asyncio.shield(_interrupted(sessionmaker, application_id, reason))
        raise
    except Exception as exc:
        log.exception("apply.submit_crashed", application_id=str(application_id))
        if stop := redirect_stop(exc):
            error = str(stop)
        elif isinstance(exc, SiteRefused):
            error = str(exc)
        elif isinstance(exc, TimeoutError):
            limit = settings.apply_deadline + (_CLOSE_GRACE_S if backstop.expired() else 0)
            error = f"took longer than {limit:g}s"
        else:
            error = f"{type(exc).__name__}: {exc}"
        return await _interrupted(sessionmaker, application_id, error)


async def _interrupted(
    sessionmaker: async_sessionmaker[AsyncSession], application_id: uuid.UUID, error: str
) -> SubmitOutcome:
    """Hand a submit that stopped partway to a person; if it had already moved on, say where."""
    async with sessionmaker() as session, session.begin():
        app = await session.get_one(Application, application_id, with_for_update=True)
        if app.status is not ApplicationStatus.SUBMITTING:
            if app.status is ApplicationStatus.SUBMITTED:
                return SubmitOutcome.SUBMITTED
            return SubmitOutcome.SKIPPED
        await _hand_over(session, app, f"submitting failed: {error}")
    return SubmitOutcome.NEEDS_HUMAN


async def _hand_over(session: AsyncSession, app: Application, reason: str) -> None:
    if app.applied_at is not None:
        reason += "; it failed after clicking submit, so check whether it went through"
    await transition_application(session, app, ApplicationStatus.NEEDS_HUMAN, reason=reason)


async def recover_stuck_submits(
    session: AsyncSession, *, settings: Settings, now: datetime | None = None
) -> list[uuid.UUID]:
    """Submits still in flight well past their deadline, from a worker that died mid-run,
    handed to a person."""
    cutoff = (now or datetime.now(UTC)) - timedelta(seconds=settings.apply_deadline) - _STUCK_AFTER
    stuck = await session.scalars(
        select(Application)
        .where(
            Application.status == ApplicationStatus.SUBMITTING,
            Application.updated_at < cutoff,
        )
        .with_for_update(skip_locked=True)
    )
    moved = []
    for app in stuck:
        await _hand_over(session, app, "submitting failed: the worker stopped partway")
        moved.append(app.id)
    return moved


def _warn_unchecked_after_submit(application_id: uuid.UUID | str, stop: PrivateRedirect) -> None:
    # The submit is real and nothing says the hop was private, so it stays submitted.
    log.warning(
        "apply.redirect_unchecked_after_submit",
        application_id=str(application_id),
        hosts=stop.hosts,
    )


async def _refill_and_submit(  # noqa: PLR0912, PLR0915
    sessionmaker: async_sessionmaker[AsyncSession],
    application_id: uuid.UUID,
    target: _Target,
    fields: list[FormField],
    sheet: AnswerSheet,
    *,
    run: _Run,
) -> SubmitOutcome:
    # Set by the dry-run or refill screenshot, or by a confirmed result before its screenshot: a
    # window that then fails to close must not throw that result away.
    kept = False
    confirmed = False
    shot: Path | None = None
    try:
        async with run.open_workspace(application_id) as workspace:
            async with asyncio.timeout(run.settings.apply_deadline) as deadline:
                page = workspace.page
                mail = _job_mail(run.verify_source, target.job.company, deadline)
                adapter, unverified = await _open_target(
                    run.adapter_for, page, target, mail, application_id
                )
                problems = await adapter.detect_blockers(page)
                if unverified and problems:
                    problems.insert(0, unverified)
                if not problems:
                    # An emailed code kept the trace off until the page let go of it.
                    await workspace.retrace()
                    problems = await _refill(adapter, page, fields, sheet, target.documents)
                # A demo never submits, whatever was approved.
                dry_run = run.settings.demo or (run.settings.apply_dry_run and not target.live)
                if problems or dry_run:
                    await workspace.retrace()
                    shot = await workspace.screenshot("dry-run" if not problems else "refill")
                    kept = True
                else:
                    if not await _claim_click(sessionmaker, application_id):
                        return SubmitOutcome.SKIPPED
                    clicked_at = datetime.now(UTC)
                    result = await adapter.submit(page)
                    unread: MailUnavailable | None = None
                    if result.blocker == CODE_REQUESTED and run.code_source is not None:
                        # The applicant's own inbox, for an application they approved to go in.
                        try:
                            code = await run.code_source(target.job.company, clicked_at)
                        except MailUnavailable as exc:
                            code, unread = None, exc
                        if code is not None:
                            # The resubmit's request carries the code too.
                            async with workspace.untraced(code):
                                await adapter.enter_code(page, code)
                                result = await adapter.submit(page, after_code=True)
                    # Before the screenshot: a confirmed submit stays submitted if it fails.
                    kept = confirmed = result.confirmed
                    shot = await workspace.screenshot(
                        "submitted" if result.confirmed else "after-submit"
                    )

    except Exception as exc:
        stop = redirect_stop(exc)
        if stop and stop.unchecked and confirmed:
            _warn_unchecked_after_submit(application_id, stop)
        elif stop:
            # A cleanup error can hide the redirect; it still ends as the guard does.
            if exc is stop:
                raise
            raise PrivateRedirect(stop.hosts, unchecked=stop.unchecked) from exc
        elif not kept:
            raise
        else:
            log.warning(
                "apply.cleanup_failed_after_result",
                application_id=str(application_id),
                exc_info=True,
            )
    except asyncio.CancelledError as exc:
        # A cancel or the backstop after a confirmed click must not undo the submit; it still
        # propagates, the worker and the backstop both need it.
        stop = redirect_stop(exc)
        if confirmed and (stop is None or stop.unchecked):
            if stop:
                _warn_unchecked_after_submit(application_id, stop)
            await asyncio.shield(_finish_confirmed(sessionmaker, application_id, result, shot))
        raise

    # Recorded only after the window has closed, so a redirect caught as it closes still
    # reaches _interrupted while the application is SUBMITTING.
    if problems or dry_run:
        await _finish(
            sessionmaker,
            application_id,
            screenshot=shot,
            event=("refill_mismatch", {"problems": problems}) if problems else ("dry_run", {}),
            reason="; ".join(problems) if problems else DRY_RUN_REASON,
        )
        return SubmitOutcome.NEEDS_HUMAN if problems else SubmitOutcome.DRY_RUN

    if result.confirmed:
        await _finish_confirmed(sessionmaker, application_id, result, shot)
        return SubmitOutcome.SUBMITTED
    payload = result.model_dump(mode="json")
    await _finish(
        sessionmaker,
        application_id,
        screenshot=shot,
        event=("submit_unconfirmed", payload),
        reason=_unconfirmed_reason(result, unread),
        # Without its code the ATS holds the application, so it can be tried again.
        clicked=result.clicked and result.blocker != CODE_REQUESTED,
        captcha=result.clicked and result.blocker == CAPTCHA_AFTER_SUBMIT,
    )
    return SubmitOutcome.NEEDS_HUMAN


def _unconfirmed_reason(result: SubmitResult, unread: MailUnavailable | None = None) -> str:
    if not result.clicked:
        return f"couldn't submit: {result.blocker or 'no submit button'}"
    if result.blocker == CODE_REQUESTED and unread and unread.reconnect:
        return (
            f"{CODE_REQUESTED}, but {unread.why}, so Teky couldn't read it and it didn't go "
            "through; reconnect Gmail in Settings, then finish it yourself"
        )
    if result.blocker == CODE_REQUESTED and unread:
        return (
            f"{CODE_REQUESTED}, but {unread.why}, so it went unread and didn't go through; "
            "finish it yourself"
        )
    if result.blocker == CODE_REQUESTED:
        return (
            f"{CODE_REQUESTED}, and Teky couldn't find or use it, so it didn't go through; "
            "finish it yourself"
        )
    if result.blocker == CAPTCHA_AFTER_SUBMIT:
        return (
            f"{CAPTCHA_AFTER_SUBMIT}, so it didn't go through; "
            "finish it yourself: solve the CAPTCHA and submit it"
            if result.form_held
            else f"{CAPTCHA_AFTER_SUBMIT}, and Teky couldn't tell whether it went through; "
            "check your email or the company's portal first, then finish it yourself if it didn't"
        )
    return "no confirmation after clicking submit; check whether it went through"


async def _claim_click(
    sessionmaker: async_sessionmaker[AsyncSession], application_id: uuid.UUID
) -> bool:
    async with sessionmaker() as session, session.begin():
        app = await session.get_one(Application, application_id, with_for_update=True)
        if app.status is not ApplicationStatus.SUBMITTING or app.applied_at is not None:
            log.warning("apply.click_refused", application_id=str(app.id), status=app.status)
            return False
        app.applied_at = datetime.now(UTC)
        return True


async def _finish_confirmed(
    sessionmaker: async_sessionmaker[AsyncSession],
    application_id: uuid.UUID,
    result: SubmitResult,
    shot: Path | None,
) -> None:
    await _finish(
        sessionmaker,
        application_id,
        screenshot=shot,
        event=("submitted", result.model_dump(mode="json")),
        confirmation=result.confirmation_text,
    )


async def _finish(
    sessionmaker: async_sessionmaker[AsyncSession],
    application_id: uuid.UUID,
    *,
    screenshot: Path | None,
    event: tuple[str, dict[str, Any]],
    reason: str | None = None,
    confirmation: str | None = None,
    clicked: bool = True,
    captcha: bool = False,
) -> None:
    """Record how a submit ended: submitted when there's no reason, else with a person."""
    async with sessionmaker() as session, session.begin():
        app = await session.get_one(Application, application_id, with_for_update=True)
        form = await get_prepared(session, app.id)
        if form is not None:
            form.final_screenshot_path = str(screenshot) if screenshot else None
            form.confirmation_text = confirmation
        if not clicked:
            # Nothing was clicked, so a later approval may try again.
            app.applied_at = None
        kind, payload = event
        record_event(
            session,
            EntityType.APPLICATION,
            app.id,
            kind,
            payload | {"screenshot": str(screenshot) if screenshot else None},
        )
        if reason is None:
            to = ApplicationStatus.SUBMITTED
        elif captcha:
            to = ApplicationStatus.CAPTCHA
        else:
            to = ApplicationStatus.NEEDS_HUMAN
        await transition_application(session, app, to, reason=reason)


async def due_for_submit(
    session: AsyncSession, *, prefs: Preferences, now: datetime | None = None
) -> list[uuid.UUID]:
    """Approved ATS applications that today's cap still has room for, oldest approval first."""
    room = prefs.daily_caps.applications_per_day - await submitted_today(
        session, prefs.zone, now or datetime.now(UTC)
    )
    if room <= 0:
        return []
    rows = await session.scalars(
        select(Application.id)
        .where(
            Application.status == ApplicationStatus.APPROVED,
            Application.channel == ApplicationChannel.ATS,
            Application.practice.is_(False),
        )
        .order_by(Application.updated_at)
        .limit(room)
    )
    return list(rows)
