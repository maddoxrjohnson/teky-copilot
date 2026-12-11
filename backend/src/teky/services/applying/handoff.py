import asyncio
import contextlib
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path

import structlog
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Page
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from teky.apply.adapters.base import (
    Adapter,
    FieldFill,
    FillError,
    StepError,
)
from teky.apply.browser import PrivateRedirect, mark_unfilled
from teky.apply.form import FormField
from teky.apply.sheet import (
    AnswerSheet,
    Documents,
)
from teky.config import Settings
from teky.db.models import Application
from teky.domain.applications import WITH_A_PERSON, ApplicationStatus
from teky.domain.enums import ApplicationChannel, EntityType
from teky.domain.state import InvalidTransition
from teky.services.applying.filling import _job_mail, _mismatch, _open_target
from teky.services.applying.prepared_forms import form_fields, form_sheet, get_prepared
from teky.services.applying.refilling import _refill_page
from teky.services.applying.submitting import _finish, captcha_held
from teky.services.applying.target import _target
from teky.services.applying.types import (
    AdapterFor,
    AlreadyClicked,
    CodeSource,
    HandoffOutcome,
    MailUnavailable,
    NothingPrepared,
    OpenWorkspace,
    VerifySource,
    Workspace,
    WrongChannel,
)
from teky.services.events import record_event
from teky.services.workflow import restate_needs_human

log = structlog.get_logger()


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
        if app.status not in WITH_A_PERSON or app.submitted_at is not None:
            raise InvalidTransition(app.status, ApplicationStatus.SUBMITTED)
        if app.applied_at is not None and not await captcha_held(session, app):
            raise AlreadyClicked(app)
        form = await get_prepared(session, app.id)
        if form is None:
            raise NothingPrepared(app)
        target = await _target(session, app, settings)
        sheet = form_sheet(form)
        reviewed = form_fields(form)

    outcome: HandoffOutcome | None = None
    try:
        async with _handoff_window(sessionmaker, application_id, open_window) as window:
            if window is None:
                return HandoffOutcome.NO_WINDOW
            page = window.page
            mail = _job_mail(verify_source, target.job.company)
            adapter, _ = await _open_target(adapter_for, page, target, mail, application_id)
            unfilled = await _fill_for_user(adapter, page, reviewed, sheet, target.documents)
            if unfilled:
                await _left_unfilled(sessionmaker, application_id, page, reviewed, unfilled)
            # Shown only now, filled in, if the window was kept out of sight while Teky worked.
            await (reveal or Page.bring_to_front)(page)
            outcome = await _watch(
                sessionmaker,
                application_id,
                adapter,
                window,
                target.job.company,
                watch_s=watch_s,
                poll_s=poll_s,
                linger_s=linger_s,
                code_source=code_source,
            )
            return outcome
    except PrivateRedirect as stop:
        if outcome is HandoffOutcome.SUBMITTED:
            log.warning("apply.handoff_stopped_after_submit", application_id=str(application_id))
            return outcome
        await _stopped(sessionmaker, application_id, str(stop))
        return HandoffOutcome.STOPPED


async def _stopped(
    sessionmaker: async_sessionmaker[AsyncSession], application_id: uuid.UUID, reason: str
) -> None:
    """The window was closed on a redirect to a private address, or one that couldn't be
    checked; say so on the application unless the user had already submitted in it."""
    log.warning("apply.handoff_stopped", application_id=str(application_id))
    async with sessionmaker() as session, session.begin():
        app = await session.get_one(Application, application_id, with_for_update=True)
        if app.status in WITH_A_PERSON and app.submitted_at is None:
            # Already with a human, so only the reason changes.
            await restate_needs_human(session, app, reason)
            record_event(
                session,
                EntityType.APPLICATION,
                app.id,
                "handoff_stopped",
                {"reason": reason},
            )


async def _watch(
    sessionmaker: async_sessionmaker[AsyncSession],
    application_id: uuid.UUID,
    adapter: Adapter,
    window: Workspace,
    company: str,
    *,
    watch_s: float,
    poll_s: float,
    linger_s: float,
    code_source: CodeSource | None,
) -> HandoffOutcome:
    """Watch the window the user was left with until the ATS confirms, it closes or time runs
    out."""
    page = window.page
    loop = asyncio.get_running_loop()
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
            try:
                code = await code_source(company, datetime.now(UTC))
            except MailUnavailable:
                # The user has the window in front of them to type it in.
                code = None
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
        if app.status not in WITH_A_PERSON:
            return
    await _finish(
        sessionmaker, application_id, screenshot=screenshot, event=("submitted_in_window", {})
    )
