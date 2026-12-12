import asyncio
import uuid
from datetime import UTC, datetime, timedelta

import structlog
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from teky.apply.browser import redirect_stop
from teky.apply.entries import is_current_employer
from teky.apply.form import FormField
from teky.apply.sheet import Answer, AnswerSheet
from teky.config import Settings
from teky.db.models import (
    Application,
    PreparedForm,
)
from teky.domain.applications import ApplicationStatus
from teky.domain.enums import ApplicationChannel, EntityType
from teky.domain.state import InvalidTransition
from teky.llm.base import LLM
from teky.preferences import PreferencesError, load_preferences
from teky.resume.models import MasterResume
from teky.services.applying.filling import (
    SiteRefused,
    _fill_form,
    _human_answers,
    _Prepared,
    _prepared_before,
    _settle,
    _source_picks,
    mail_pushes_back,
)
from teky.services.applying.prepared_forms import _summary, dump_items, get_prepared
from teky.services.applying.target import (
    CHROME_ONLY,
    CURRENT_EMPLOYER,
    NO_COMPANY_LINK,
    _moved_on,
    _Target,
    _target,
)
from teky.services.applying.types import (
    _CLOSE_GRACE_S,
    PREPARABLE,
    AdapterFor,
    Blocker,
    OpenWorkspace,
    VerifySource,
    WrongChannel,
    _Run,
)
from teky.services.events import record_event
from teky.services.jobs import lacks_company_link
from teky.services.meanings import MeaningIndex
from teky.services.open_questions import place_open_wordings
from teky.services.workflow import fills_in_chrome_only, transition_application

log = structlog.get_logger()


async def _leave_to_chrome(session: AsyncSession, app: Application) -> None:
    """Never opened by Teky's browser. One nobody has reviewed yet goes to the copilot like a new
    one would; any other waits with the user, who can send it to his Chrome."""
    if app.status is not ApplicationStatus.TAILORED:
        await _settle(session, app, ApplicationStatus.NEEDS_HUMAN, CHROME_ONLY)
        return
    app.channel = ApplicationChannel.COPILOT
    record_event(
        session,
        EntityType.APPLICATION,
        app.id,
        "channel_changed",
        {"from": ApplicationChannel.ATS, "to": ApplicationChannel.COPILOT},
    )
    await transition_application(session, app, ApplicationStatus.PENDING_REVIEW)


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
        if is_current_employer(target.job.company, master, datetime.now(UTC).date()):
            reason = CURRENT_EMPLOYER.format(company=target.job.company)
            await _drop_form(session, app, target, await _human_answers(session, app.id), reason)
            await _settle(session, app, ApplicationStatus.NEEDS_HUMAN, reason)
            return None
        if lacks_company_link(target.url, target.feed_links, target.ats_job_id):
            await _settle(session, app, ApplicationStatus.NEEDS_HUMAN, NO_COMPANY_LINK)
            return None
        if fills_in_chrome_only(target.url):
            await _leave_to_chrome(session, app)
            return None
        earlier = await _human_answers(session, app.id)
        made = await _source_picks(session, app.id)
        prepared_before = await _prepared_before(session, app.id)

    # One per prepare, so its cap on model calls covers every page of the form.
    meanings = MeaningIndex(sessionmaker, llm, settings) if llm is not None else None
    run = _Run(
        settings=settings,
        open_workspace=open_workspace,
        adapter_for=adapter_for,
        master=master,
        llm=llm,
        verify_source=verify_source,
        fill_essay_drafts=_fills_essay_drafts(settings),
        tick_terms_boxes=ticks_terms_boxes(settings),
        meanings=meanings,
    )
    reached = False

    async def form_reached() -> None:
        # Its own transaction, so it survives a crash or a killed worker later in the run.
        nonlocal reached
        if reached:
            return
        reached = True
        async with sessionmaker() as session, session.begin():
            record_event(session, EntityType.APPLICATION, application_id, "form_reached", {})

    try:
        async with (
            asyncio.timeout(settings.apply_deadline + _CLOSE_GRACE_S) as backstop,
            mail_pushes_back(backstop),
        ):
            prepared = await _fill_form(
                application_id,
                target,
                run,
                earlier=earlier,
                made=made,
                prepared_before=prepared_before,
                on_form=None if prepared_before else form_reached,
            )
    except Exception as exc:
        log.exception("apply.prepare_crashed", application_id=str(application_id))
        if stop := redirect_stop(exc):
            reason = str(stop)
        elif isinstance(exc, SiteRefused):
            reason = str(exc)
        elif isinstance(exc, TimeoutError):
            limit = settings.apply_deadline + (_CLOSE_GRACE_S if backstop.expired() else 0)
            reason = f"preparing the form took longer than {limit:g}s"
        else:
            reason = f"preparing the form failed: {type(exc).__name__}: {exc}"
        await _prepare_failed(sessionmaker, application_id, target, earlier, reason)
        return None

    stored = await _finish(sessionmaker, application_id, target, prepared)
    if meanings is not None:
        # After the form is committed, so the list sees it; the index's caps cover this too.
        await place_open_wordings(sessionmaker, application_id, meanings, settings)
    return stored


async def _finish(
    sessionmaker: async_sessionmaker[AsyncSession],
    application_id: uuid.UUID,
    target: _Target,
    prepared: _Prepared,
) -> PreparedForm | None:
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


async def _prepare_failed(
    sessionmaker: async_sessionmaker[AsyncSession],
    application_id: uuid.UUID,
    target: _Target,
    earlier: dict[str, tuple[FormField, Answer]],
    reason: str,
) -> None:
    async with sessionmaker() as session, session.begin():
        app = await session.get_one(Application, application_id, with_for_update=True)
        if await _moved_on(session, app, target):
            return
        await _drop_form(session, app, target, earlier, reason)
        record_event(session, EntityType.APPLICATION, app.id, "prepare_failed", {"reason": reason})
        await _settle(session, app, ApplicationStatus.NEEDS_HUMAN, reason)


async def _drop_form(
    session: AsyncSession,
    app: Application,
    target: _Target,
    earlier: dict[str, tuple[FormField, Answer]],
    reason: str,
) -> None:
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


def _fills_essay_drafts(settings: Settings) -> bool:
    # Without readable preferences an essay draft stops, as it always has.
    try:
        return load_preferences(settings.preferences_path).fill_essay_drafts
    except PreferencesError:
        return False


def ticks_terms_boxes(settings: Settings) -> bool:
    # Without readable preferences a terms box stops, as it always has.
    try:
        return load_preferences(settings.preferences_path).tick_terms_boxes
    except PreferencesError:
        return False


async def due_for_prepare(
    session: AsyncSession, *, settled_for: timedelta = timedelta(minutes=5)
) -> list[uuid.UUID]:
    """Tailored ATS applications whose prepare was never queued (or was lost)."""
    rows = await session.scalars(
        select(Application.id).where(
            Application.status == ApplicationStatus.TAILORED,
            Application.channel == ApplicationChannel.ATS,
            Application.practice.is_(False),
            Application.updated_at < datetime.now(UTC) - settled_for,
        )
    )
    return list(rows)
