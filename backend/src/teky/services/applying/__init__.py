"""Filling in and submitting ATS application forms, in two stages with a person in between.

prepare_application fills the form without submitting it, so the reviewer sees exactly what
will be sent. submit_application fills it again from the reviewed answers and only clicks
submit once the page reads back the same.
"""

import asyncio
import contextlib
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import structlog
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Page
from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from teky.apply.adapters.base import (
    CAPTCHA_AFTER_SUBMIT,
    CODE_REQUESTED,
    Adapter,
    FieldFill,
    FillError,
    StepError,
)
from teky.apply.browser import mark_unfilled
from teky.apply.form import FormField
from teky.apply.sheet import (
    AnswerSheet,
    Documents,
)
from teky.config import Settings
from teky.db.locks import Lock
from teky.db.models import (
    Application,
    PreparedForm,
    ReviewItem,
)
from teky.domain.applications import ApplicationStatus
from teky.domain.clock import day_start
from teky.domain.enums import ApplicationChannel, EntityType, ReviewKind, ReviewStatus
from teky.domain.jobs import aggregator_link
from teky.domain.state import InvalidTransition
from teky.llm.base import LLM
from teky.preferences import Preferences
from teky.resume.models import MasterResume
from teky.services.applying.filling import (
    _fill_form,
    _human_answers,
    _mismatch,
    _open,
    _Prepared,
    _settle,
)
from teky.services.applying.prepared_forms import (
    _summary,
    dump_items,
    edit_answers,
    form_fields,
    form_sheet,
    get_prepared,
    missing_required,
)
from teky.services.applying.refilling import _refill, _refill_page, with_reviewed_options
from teky.services.applying.target import NO_COMPANY_LINK, _moved_on, _Target, _target
from teky.services.applying.types import (
    _STUCK_AFTER,
    DRY_RUN_REASON,
    EDITABLE,
    PREPARABLE,
    AdapterFor,
    AlreadyClicked,
    AnswerEdit,
    AnswersLocked,
    Blocker,
    CodeSource,
    HandoffOutcome,
    InvalidAnswer,
    NothingPrepared,
    OpenWorkspace,
    SubmitOutcome,
    VerifySource,
    Workspace,
    WrongChannel,
    already_clicked,
)
from teky.services.events import record_event
from teky.services.workflow import transition_application

log = structlog.get_logger()

__all__ = [
    "DRY_RUN_REASON",
    "EDITABLE",
    "NO_COMPANY_LINK",
    "PREPARABLE",
    "AdapterFor",
    "AlreadyClicked",
    "AnswerEdit",
    "AnswerSheet",
    "AnswersLocked",
    "Blocker",
    "CodeSource",
    "FormField",
    "HandoffOutcome",
    "InvalidAnswer",
    "NothingPrepared",
    "OpenWorkspace",
    "SubmitOutcome",
    "VerifySource",
    "Workspace",
    "WrongChannel",
    "already_clicked",
    "due_for_prepare",
    "due_for_submit",
    "dump_items",
    "edit_answers",
    "form_fields",
    "form_sheet",
    "get_prepared",
    "hand_off",
    "missing_required",
    "prepare_application",
    "recover_stuck_submits",
    "submit_application",
    "submitted_today",
    "with_reviewed_options",
]


async def prepare_application(
    sessionmaker: async_sessionmaker[AsyncSession],
    application_id: uuid.UUID,
    *,
    settings: Settings,
    master: MasterResume | None,
    llm: LLM | None,
    open_workspace: OpenWorkspace,
    adapter_for: AdapterFor,
    verify_source: VerifySource | None = None,
) -> PreparedForm | None:
    """Fill the form without submitting it; None when it went to a person instead of review.

    Like tailoring, the slow part (browser and LLM) runs with no transaction open.
    """
    async with sessionmaker() as session, session.begin():
        app = await session.get_one(Application, application_id)
        if app.channel is not ApplicationChannel.ATS:
            raise WrongChannel(app)
        if app.status not in PREPARABLE:
            raise InvalidTransition(app.status, ApplicationStatus.PENDING_REVIEW)
        target = await _target(session, app, settings)
        if aggregator_link(target.url):
            await _settle(session, app, ApplicationStatus.NEEDS_HUMAN, NO_COMPANY_LINK)
            return None
        earlier = await _human_answers(session, app.id)

    try:
        async with asyncio.timeout(settings.apply_deadline):
            prepared = await _fill_form(
                application_id,
                target,
                settings=settings,
                master=master,
                llm=llm,
                open_workspace=open_workspace,
                adapter_for=adapter_for,
                verify_source=verify_source,
                earlier=earlier,
            )
    except Exception as exc:
        log.exception("apply.prepare_crashed", application_id=str(application_id))
        reason = (
            f"preparing the form took longer than {settings.apply_deadline:g}s"
            if isinstance(exc, TimeoutError)
            else f"preparing the form failed: {type(exc).__name__}: {exc}"
        )
        async with sessionmaker() as session, session.begin():
            app = await session.get_one(Application, application_id, with_for_update=True)
            if await _moved_on(session, app, target):
                return None
            # A stale form must not be what a later approval submits, but what a person answered
            # on it waits for the next run, as it would for pages a run never reached.
            if (form := await get_prepared(session, app.id)) is not None and earlier:
                kept = _Prepared(
                    form.adapter,
                    [f for f, _ in earlier.values()],
                    AnswerSheet(answers=[a for _, a in earlier.values()], unanswered=[]),
                    None,
                    [Blocker(reason="page", detail=reason)],
                    None,
                )
                await _store(session, app, target, kept)
            elif form is not None:
                await session.delete(form)
            record_event(
                session, EntityType.APPLICATION, app.id, "prepare_failed", {"reason": reason}
            )
            await _settle(session, app, ApplicationStatus.NEEDS_HUMAN, reason)
        return None

    async with sessionmaker() as session, session.begin():
        app = await session.get_one(Application, application_id, with_for_update=True)
        if await _moved_on(session, app, target):
            return None
        form = await _store(session, app, target, prepared)
        record_event(
            session,
            EntityType.APPLICATION,
            app.id,
            "form_prepared",
            {
                "adapter": prepared.adapter,
                "fields": len(prepared.fields),
                "answered": len(prepared.sheet.answers),
                "blockers": dump_items(prepared.blockers),
            },
        )
        if prepared.blockers:
            await _settle(session, app, ApplicationStatus.NEEDS_HUMAN, _summary(prepared.blockers))
            return None
        await _settle(session, app, ApplicationStatus.PENDING_REVIEW)
        log.info("apply.prepared", application_id=str(app.id), adapter=prepared.adapter)
        return form


async def _store(
    session: AsyncSession, app: Application, target: _Target, prepared: _Prepared
) -> PreparedForm:
    form = await get_prepared(session, app.id)
    if form is None:
        form = PreparedForm(application_id=app.id)
        session.add(form)
    form.resume_version_id = target.resume_version_id
    form.adapter = prepared.adapter
    form.form_url = target.url
    form.fields = dump_items(prepared.fields)
    form.answers = dump_items(prepared.sheet.answers)
    form.unanswered = dump_items(prepared.sheet.unanswered)
    form.blockers = dump_items(prepared.blockers)
    form.fill_report = dump_items(prepared.report.fields) if prepared.report else []
    form.screenshot_path = str(prepared.screenshot) if prepared.screenshot else None
    form.final_screenshot_path = None
    form.confirmation_text = None
    form.prepared_at = datetime.now(UTC)
    form.edited_at = None
    await session.flush()
    return form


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


async def _not_ready(session: AsyncSession, app: Application, form: PreparedForm) -> str | None:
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
    if app.channel is not ApplicationChannel.ATS or app.status is not ApplicationStatus.APPROVED:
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
            await transition_application(session, app, ApplicationStatus.SUBMITTING)
            await transition_application(session, app, ApplicationStatus.NEEDS_HUMAN, reason=form)
            return SubmitOutcome.NEEDS_HUMAN
        fields = form_fields(form)
        sheet = form_sheet(form)
        target = await _target(session, app, settings)

    try:
        async with asyncio.timeout(settings.apply_deadline):
            return await _refill_and_submit(
                sessionmaker,
                application_id,
                target,
                fields,
                sheet,
                settings=settings,
                open_workspace=open_workspace,
                adapter_for=adapter_for,
                code_source=code_source,
                verify_source=verify_source,
            )
    except asyncio.CancelledError:
        # The worker cancels a job past its timeout or on shutdown. Left in submitting, the
        # application would hold a slot of the daily cap and never reach a person.
        log.warning("apply.submit_cancelled", application_id=str(application_id))
        await asyncio.shield(_interrupted(sessionmaker, application_id, "it was cancelled"))
        raise
    except Exception as exc:
        log.exception("apply.submit_crashed", application_id=str(application_id))
        error = (
            f"took longer than {settings.apply_deadline:g}s"
            if isinstance(exc, TimeoutError)
            else f"{type(exc).__name__}: {exc}"
        )
        moved = await _interrupted(sessionmaker, application_id, error)
        return SubmitOutcome.NEEDS_HUMAN if moved else SubmitOutcome.SKIPPED


async def _interrupted(
    sessionmaker: async_sessionmaker[AsyncSession], application_id: uuid.UUID, error: str
) -> bool:
    """Hand a submit that stopped partway to a person; False if it had already moved on."""
    async with sessionmaker() as session, session.begin():
        app = await session.get_one(Application, application_id, with_for_update=True)
        if app.status is not ApplicationStatus.SUBMITTING:
            return False
        await _hand_over(session, app, f"submitting failed: {error}")
    return True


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


async def _refill_and_submit(
    sessionmaker: async_sessionmaker[AsyncSession],
    application_id: uuid.UUID,
    target: _Target,
    fields: list[FormField],
    sheet: AnswerSheet,
    *,
    settings: Settings,
    open_workspace: OpenWorkspace,
    adapter_for: AdapterFor,
    code_source: CodeSource | None,
    verify_source: VerifySource | None,
) -> SubmitOutcome:
    adapter = adapter_for(target.url)
    async with open_workspace(application_id) as workspace:
        page = workspace.page
        await _open(adapter, page, target.url, verify_source)
        problems = await adapter.detect_blockers(page)
        if not problems:
            problems = await _refill(adapter, page, fields, sheet, target.documents)
        # A demo never submits, whatever was approved.
        dry_run = settings.demo or (settings.apply_dry_run and not target.live)
        if problems or dry_run:
            shot = await workspace.screenshot("dry-run" if not problems else "refill")
            reason = "; ".join(problems) if problems else DRY_RUN_REASON
            await _finish(
                sessionmaker,
                application_id,
                screenshot=shot,
                event=("refill_mismatch", {"problems": problems}) if problems else ("dry_run", {}),
                reason=reason,
            )
            return SubmitOutcome.NEEDS_HUMAN if problems else SubmitOutcome.DRY_RUN

        if not await _claim_click(sessionmaker, application_id):
            return SubmitOutcome.SKIPPED
        clicked_at = datetime.now(UTC)
        result = await adapter.submit(page)
        if result.blocker == CODE_REQUESTED and code_source is not None:
            # The applicant's own inbox, for an application they approved to go in.
            code = await code_source(target.job.company, clicked_at)
            if code is not None:
                # The resubmit's request carries the code too.
                async with workspace.untraced(code):
                    await adapter.enter_code(page, code)
                    result = await adapter.submit(page, after_code=True)
        shot = await workspace.screenshot("submitted" if result.confirmed else "after-submit")

    payload = result.model_dump(mode="json")
    if result.confirmed:
        await _finish(
            sessionmaker,
            application_id,
            screenshot=shot,
            event=("submitted", payload),
            confirmation=result.confirmation_text,
        )
        return SubmitOutcome.SUBMITTED
    if not result.clicked:
        reason = f"couldn't submit: {result.blocker or 'no submit button'}"
    elif result.blocker == CODE_REQUESTED:
        reason = (
            f"{CODE_REQUESTED}, and Teky couldn't find or use it, so it didn't go through; "
            "finish it in a window"
        )
    elif result.blocker == CAPTCHA_AFTER_SUBMIT:
        reason = (
            f"{CAPTCHA_AFTER_SUBMIT}, so it didn't go through; "
            "finish it in a window to solve the CAPTCHA and submit it yourself"
        )
    else:
        reason = "no confirmation after clicking submit; check whether it went through"
    await _finish(
        sessionmaker,
        application_id,
        screenshot=shot,
        event=("submit_unconfirmed", payload),
        reason=reason,
        # Without its code the ATS holds the application, so it can be tried again.
        clicked=result.clicked and result.blocker != CODE_REQUESTED,
    )
    return SubmitOutcome.NEEDS_HUMAN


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


async def _finish(
    sessionmaker: async_sessionmaker[AsyncSession],
    application_id: uuid.UUID,
    *,
    screenshot: Path | None,
    event: tuple[str, dict[str, Any]],
    reason: str | None = None,
    confirmation: str | None = None,
    clicked: bool = True,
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
        to = ApplicationStatus.SUBMITTED if reason is None else ApplicationStatus.NEEDS_HUMAN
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
        )
        .order_by(Application.updated_at)
        .limit(room)
    )
    return list(rows)


async def due_for_prepare(
    session: AsyncSession, *, settled_for: timedelta = timedelta(minutes=5)
) -> list[uuid.UUID]:
    """Tailored ATS applications whose prepare was never queued (or was lost)."""
    rows = await session.scalars(
        select(Application.id).where(
            Application.status == ApplicationStatus.TAILORED,
            Application.channel == ApplicationChannel.ATS,
            Application.updated_at < datetime.now(UTC) - settled_for,
        )
    )
    return list(rows)


async def hand_off(
    sessionmaker: async_sessionmaker[AsyncSession],
    application_id: uuid.UUID,
    *,
    settings: Settings,
    open_window: OpenWorkspace,
    adapter_for: AdapterFor,
    watch_s: float = 1800.0,
    poll_s: float = 1.0,
    linger_s: float = 60.0,
    reveal: Callable[[Page], Awaitable[None]] | None = None,
    code_source: CodeSource | None = None,
    verify_source: VerifySource | None = None,
) -> HandoffOutcome:
    """Fill the reviewed form in a window the user can see, and leave the submit to them.

    For a submit a CAPTCHA holds up: Teky never solves one. The page is watched for the ATS's
    confirmation; if the window closes first, the confirmation email settles it instead.
    """
    async with sessionmaker() as session, session.begin():
        app = await session.get_one(Application, application_id, with_for_update=True)
        if app.channel is not ApplicationChannel.ATS:
            raise WrongChannel(app)
        if app.status is not ApplicationStatus.NEEDS_HUMAN or app.submitted_at is not None:
            raise InvalidTransition(app.status, ApplicationStatus.SUBMITTED)
        if app.applied_at is not None:
            raise AlreadyClicked(app)
        form = await get_prepared(session, app.id)
        if form is None:
            raise NothingPrepared(app)
        target = await _target(session, app, settings)
        sheet = form_sheet(form)
        reviewed = form_fields(form)

    adapter = adapter_for(target.url)
    loop = asyncio.get_running_loop()
    async with _handoff_window(sessionmaker, application_id, open_window) as window:
        if window is None:
            return HandoffOutcome.NO_WINDOW
        page = window.page
        await _open(adapter, page, target.url, verify_source)
        unfilled = await _fill_for_user(adapter, page, reviewed, sheet, target.documents)
        if unfilled:
            await _left_unfilled(sessionmaker, application_id, page, reviewed, unfilled)
        # Shown only now, filled in, if the window was kept out of sight while Teky worked.
        await (reveal or Page.bring_to_front)(page)
        deadline = loop.time() + watch_s
        code_tried = False
        # The page left for the user can already read like a confirmation ("thank you for your
        # interest"), so that only counts once it has changed since: a new URL, or a look
        # where it didn't read that way.
        revealed_at = page.url
        armed = not await _confirmed(adapter, page)
        while loop.time() < deadline:
            if page.is_closed():
                return HandoffOutcome.CLOSED
            seen = await _confirmed(adapter, page)
            confirmed = seen and (armed or page.url != revealed_at)
            armed = armed or not seen
            # The user's click brought up the emailed-code step: type it in for them, and leave
            # the resubmit to them like the first submit.
            if (
                not confirmed
                and not code_tried
                and code_source is not None
                and await adapter.code_requested(page)
            ):
                code_tried = True
                code = await code_source(target.job.company, datetime.now(UTC))
                if code is not None:
                    with contextlib.suppress(PlaywrightError, FillError):
                        await adapter.enter_code(page, code)
            if confirmed:
                shot = await window.screenshot("submitted-by-you")
                await _submitted_in_window(sessionmaker, application_id, shot)
                # Left up a while so the user sees the confirmation too, unless they close it.
                # (Playwright reads a zero timeout as no timeout at all.)
                if linger_s > 0:
                    with contextlib.suppress(PlaywrightError):
                        await page.wait_for_event("close", timeout=linger_s * 1000)
                return HandoffOutcome.SUBMITTED
            await asyncio.sleep(poll_s)
    return HandoffOutcome.TIMED_OUT


async def _confirmed(adapter: Adapter, page: Page) -> bool:
    try:
        return await adapter.confirmed(page)
    except PlaywrightError:
        # Closed, or mid-navigation after the user's click; the next look tells which.
        return False


@contextlib.asynccontextmanager
async def _handoff_window(
    sessionmaker: async_sessionmaker[AsyncSession],
    application_id: uuid.UUID,
    open_window: OpenWorkspace,
) -> AsyncIterator[Workspace | None]:
    """The hand-off's window, recorded as handed off only once it's open; None if it won't
    open (Windows Chrome that didn't start, say), so the dashboard never says it was."""
    async with contextlib.AsyncExitStack() as stack:
        try:
            window = await stack.enter_async_context(open_window(application_id))
        except Exception as exc:
            log.warning("apply.handoff_failed", application_id=str(application_id))
            async with sessionmaker() as session, session.begin():
                record_event(
                    session,
                    EntityType.APPLICATION,
                    application_id,
                    "handoff_failed",
                    {"reason": f"{type(exc).__name__}: {exc}"[:500]},
                )
            window = None
        else:
            async with sessionmaker() as session, session.begin():
                app = await session.get_one(Application, application_id, with_for_update=True)
                app.handed_off_at = datetime.now(UTC)
                record_event(session, EntityType.APPLICATION, app.id, "handed_off", {})
        yield window


async def _fill_for_user(
    adapter: Adapter,
    page: Page,
    reviewed: Sequence[FormField],
    sheet: AnswerSheet,
    documents: Documents,
) -> list[FieldFill]:
    """Page by page up to the one with submit on it, which is the user's to click. Returns the
    reviewed answers that didn't take, for the user to see to."""
    unfilled: list[FieldFill] = []
    while True:
        try:
            _, report = await _refill_page(adapter, page, reviewed, sheet, documents)
            unfilled += report.mismatches
            if not await adapter.next_step(page):
                return unfilled
        except StepError:
            # The window shows why; the user takes it from there.
            return unfilled


async def _left_unfilled(
    sessionmaker: async_sessionmaker[AsyncSession],
    application_id: uuid.UUID,
    page: Page,
    reviewed: Sequence[FormField],
    unfilled: Sequence[FieldFill],
) -> None:
    """Say what the hand-off couldn't fill, on the application's timeline and in the window."""
    # The fill names an answer whose field wasn't on the page by its key; the review has its label.
    labels = {f.key: f.label for f in reviewed}
    named = [f.model_copy(update={"label": labels.get(f.field_key, f.label)}) for f in unfilled]
    keys = [f.field_key for f in named]
    # Keys only: what the page showed can quote the answer.
    log.warning("apply.handoff_unfilled", application_id=str(application_id), fields=keys)
    async with sessionmaker() as session, session.begin():
        record_event(
            session,
            EntityType.APPLICATION,
            application_id,
            "handoff_unfilled",
            {"fields": [_mismatch(f).detail for f in named]},
        )
    with contextlib.suppress(PlaywrightError):
        await mark_unfilled(page, keys, [f.label for f in named])


async def _submitted_in_window(
    sessionmaker: async_sessionmaker[AsyncSession], application_id: uuid.UUID, screenshot: Path
) -> None:
    async with sessionmaker() as session:
        app = await session.get_one(Application, application_id)
        # The confirmation email may have got there first.
        if app.status is not ApplicationStatus.NEEDS_HUMAN:
            return
    await _finish(
        sessionmaker, application_id, screenshot=screenshot, event=("submitted_in_window", {})
    )
