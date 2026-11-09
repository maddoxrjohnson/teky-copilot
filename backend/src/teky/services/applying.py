"""Filling in and submitting ATS application forms, in two stages with a person in between.

prepare_application fills the form without submitting it, so the reviewer sees exactly what
will be sent. submit_application fills it again from the reviewed answers and only clicks
submit once the page reads back the same.
"""

import asyncio
import contextlib
import shutil
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import urlsplit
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
    FillReport,
    StepError,
)
from teky.apply.answers import map_answers
from teky.apply.browser import artifacts_for, mark_unfilled
from teky.apply.entries import wanted
from teky.apply.escalation import Reason, decide
from teky.apply.form import CHOICE_KINDS, FormField
from teky.apply.profile import Profile, ProfileError, Schema, load_profile
from teky.apply.sheet import (
    DETERMINISTIC_CONFIDENCE,
    Answer,
    AnswerSheet,
    Documents,
    JobContext,
    Unanswered,
)
from teky.config import Settings
from teky.db.locks import Lock
from teky.db.models import (
    Application,
    Company,
    Job,
    JobSourceRecord,
    PreparedForm,
    ResumeVersion,
    ReviewItem,
)
from teky.domain.applications import ApplicationStatus
from teky.domain.clock import day_start
from teky.domain.enums import ApplicationChannel, EntityType, ReviewKind, ReviewStatus
from teky.domain.state import InvalidTransition
from teky.llm.base import LLM
from teky.preferences import Preferences
from teky.resume.models import MasterResume
from teky.services.events import record_event
from teky.services.workflow import transition_application

log = structlog.get_logger()

# A form can be (re)prepared from these; the stale form of one in review is replaced.
PREPARABLE = frozenset(
    {ApplicationStatus.TAILORED, ApplicationStatus.PENDING_REVIEW, ApplicationStatus.NEEDS_HUMAN}
)
# Answers can be edited while a person still has to approve them.
EDITABLE = frozenset({ApplicationStatus.PENDING_REVIEW, ApplicationStatus.NEEDS_HUMAN})
DRY_RUN_REASON = "dry run: ready to submit"
# Beyond the apply deadline, how long a submit may sit in flight before it's taken as dead.
_STUCK_AFTER = timedelta(minutes=10)


class Workspace(Protocol):
    """One application's browser page, as apply.browser.ApplySession gives it."""

    @property
    def page(self) -> Page: ...

    async def screenshot(self, name: str) -> Path: ...

    def untraced(self, *secrets: str) -> AbstractAsyncContextManager[None]:
        """Keeps what's typed and sent inside out of the session's trace."""
        ...


OpenWorkspace = Callable[[uuid.UUID], AbstractAsyncContextManager[Workspace]]
# The security code an ATS emailed for a submit: (company, sent no earlier than) -> the code.
CodeSource = Callable[[str, datetime], Awaitable[str | None]]
# The link (or code) Workday emails to confirm a new account: (tenant, sent no earlier than).
VerifySource = Callable[[str, datetime], Awaitable[str | None]]
AdapterFor = Callable[[str], Adapter]


class WrongChannel(Exception):
    def __init__(self, app: Application) -> None:
        super().__init__(f"application {app.id} goes through the {app.channel} channel")
        self.app = app


class InvalidAnswer(ValueError):
    pass


class AnswersLocked(Exception):
    pass


class Blocker(Schema):
    # An escalation.Reason, "page" for what the adapter saw, or "fill_mismatch".
    reason: str
    detail: str
    field_key: str | None = None


class AnswerEdit(Schema):
    field_key: str
    # None clears the answer.
    value: str | list[str] | None


class NothingPrepared(Exception):
    def __init__(self, app: Application) -> None:
        super().__init__(f"application {app.id} has no prepared form to hand over")
        self.app = app


class AlreadyClicked(Exception):
    def __init__(self, app: Application) -> None:
        super().__init__(already_clicked(app))
        self.app = app


def already_clicked(app: Application) -> str | None:
    """Why the form mustn't go out again: Teky clicked submit and never saw the result."""
    if app.applied_at is None:
        return None
    return (
        f"submit was already clicked at {app.applied_at.isoformat()}; check the company's "
        "portal before applying again by hand"
    )


class HandoffOutcome(StrEnum):
    SUBMITTED = "submitted"
    # The window closed without a confirmation page; the ATS's email can still settle it.
    CLOSED = "closed"
    TIMED_OUT = "timed_out"
    # The window couldn't be opened, so nothing was handed over.
    NO_WINDOW = "no_window"


class SubmitOutcome(StrEnum):
    SUBMITTED = "submitted"
    DRY_RUN = "dry_run"
    NEEDS_HUMAN = "needs_human"
    # Today's cap is used up; the application stays approved for tomorrow.
    CAPPED = "capped"
    # Not approved (any more), already submitted, or not an ATS application.
    SKIPPED = "skipped"


@dataclass(frozen=True, slots=True)
class _Target:
    url: str
    job: JobContext
    documents: Documents
    status: ApplicationStatus
    resume_version_id: uuid.UUID | None
    live: bool = False


def form_fields(form: PreparedForm) -> list[FormField]:
    return [FormField.model_validate(f) for f in form.fields]


def form_sheet(form: PreparedForm) -> AnswerSheet:
    return AnswerSheet(
        answers=[Answer.model_validate(a) for a in form.answers],
        unanswered=[Unanswered.model_validate(u) for u in form.unanswered],
    )


def missing_required(fields: Sequence[FormField], sheet: AnswerSheet) -> list[str]:
    return [f.key for f in fields if f.required and sheet.answer_for(f.key) is None]


def dump_items(items: Sequence[Schema]) -> list[dict[str, Any]]:
    return [item.model_dump(mode="json") for item in items]


def _summary(blockers: Sequence[Blocker]) -> str:
    return "; ".join(b.detail for b in blockers)


async def get_prepared(session: AsyncSession, application_id: uuid.UUID) -> PreparedForm | None:
    form: PreparedForm | None = await session.scalar(
        select(PreparedForm).where(PreparedForm.application_id == application_id)
    )
    return form


async def _target(session: AsyncSession, app: Application, settings: Settings) -> _Target:
    job = await session.get_one(Job, app.job_id)
    company = await session.get_one(Company, job.company_id)
    resume = None
    if app.resume_version_id is not None:
        version = await session.get_one(ResumeVersion, app.resume_version_id)
        if version.pdf_path:
            resume = _named_resume(Path(version.pdf_path), app.id, settings)
    platforms = await session.scalars(
        select(JobSourceRecord.source)
        .where(JobSourceRecord.job_id == job.id)
        .order_by(JobSourceRecord.seen_at.desc())
    )
    return _Target(
        url=job.apply_url,
        job=JobContext(
            title=job.title,
            company=company.name,
            description=job.description or "",
            platforms=tuple(dict.fromkeys(platforms)),
        ),
        documents=Documents(resume=resume),
        status=app.status,
        resume_version_id=app.resume_version_id,
        live=app.submit_live,
    )


def _named_resume(pdf: Path, application_id: uuid.UUID, settings: Settings) -> Path:
    # Stored resumes are named by hash, and the upload's file name is what a recruiter sees.
    try:
        name = f"{load_profile(settings.profile_path).full_name} Resume.pdf"
    except ProfileError:
        return pdf
    if not pdf.is_file():
        return pdf
    named = artifacts_for(settings.artifacts_dir, application_id) / name
    named.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(pdf, named)
    return named


async def _settle(
    session: AsyncSession, app: Application, to: ApplicationStatus, reason: str | None = None
) -> None:
    """Move a preparable application to `to` by way of tailored, so its review is a new one."""
    if app.status is not ApplicationStatus.TAILORED:
        await transition_application(session, app, ApplicationStatus.TAILORED)
    await transition_application(session, app, to, reason=reason)


@dataclass(frozen=True, slots=True)
class _Prepared:
    adapter: str
    fields: list[FormField]
    sheet: AnswerSheet
    report: FillReport | None
    blockers: list[Blocker]
    screenshot: Path | None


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
        if _aggregator_only(target.url):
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


NO_COMPANY_LINK = "No company application link yet"


def _aggregator_only(url: str) -> bool:
    # Adzuna's link only redirects to the real posting, and Teky never follows it; the job
    # waits until ATS linking finds the company's own page.
    host = urlsplit(url).hostname or ""
    return "adzuna" in host.split(".")


async def _moved_on(session: AsyncSession, app: Application, target: _Target) -> bool:
    if app.status is target.status and app.resume_version_id == target.resume_version_id:
        return False
    log.warning("apply.prepare_discarded", application_id=str(app.id), status=app.status)
    record_event(
        session,
        EntityType.APPLICATION,
        app.id,
        "prepare_discarded",
        {"reason": f"the application changed (now {app.status}) while its form was filled"},
    )
    return True


async def _human_answers(
    session: AsyncSession, application_id: uuid.UUID
) -> dict[str, tuple[FormField, Answer]]:
    """What a person answered on the form prepared before, kept when it's prepared again and
    the question is still the same. A Workday form shows its later pages only once the earlier
    ones are answered, so it can take more than one prepare to see all of it."""
    form = await get_prepared(session, application_id)
    if form is None:
        return {}
    fields = {f.key: f for f in form_fields(form)}
    return {
        a.field_key: (fields[a.field_key], a)
        for a in form_sheet(form).answers
        if a.source == "human" and a.field_key in fields
    }


async def _open(adapter: Adapter, page: Page, url: str, verify_source: VerifySource | None) -> None:
    await adapter.open(page, url)
    check = await adapter.email_check(page)
    if check is None or verify_source is None:
        return
    # The applicant's own inbox, for the account Teky made to apply with.
    proof = await verify_source(check.tenant, check.since)
    if proof is None:
        return
    try:
        await adapter.verify_email(page, proof)
    except (FillError, PlaywrightError) as exc:
        # Left on the page that asks for it, which detect_blockers reports.
        log.warning("apply.verify_failed", error=type(exc).__name__)


@dataclass(frozen=True, slots=True)
class _Step:
    fields: list[FormField]
    sheet: AnswerSheet
    report: FillReport
    blockers: list[Blocker]


async def _fill_form(
    application_id: uuid.UUID,
    target: _Target,
    *,
    settings: Settings,
    master: MasterResume | None,
    llm: LLM | None,
    open_workspace: OpenWorkspace,
    adapter_for: AdapterFor,
    verify_source: VerifySource | None = None,
    earlier: dict[str, tuple[FormField, Answer]] | None = None,
) -> _Prepared:
    profile = load_profile(settings.profile_path)
    adapter = adapter_for(target.url)
    async with open_workspace(application_id) as workspace:
        page = workspace.page
        await _open(adapter, page, target.url, verify_source)
        blockers = await _detected(adapter, page)
        # Past a login wall or a CAPTCHA the form isn't the real one yet, if there is one at all.
        reached = not blockers
        steps: list[_Step] = []
        while not blockers:
            try:
                step = await _prepare_step(
                    adapter,
                    page,
                    profile,
                    target,
                    settings=settings,
                    master=master,
                    llm=llm,
                    earlier=earlier or {},
                )
            except StepError as exc:
                blockers.append(Blocker(reason="page", detail=str(exc)))
                break
            steps.append(step)
            blockers += step.blockers
            # A required question with no answer keeps a paged form on its page anyway.
            if any(b.reason in ("page", Reason.REQUIRED_UNANSWERED) for b in blockers):
                break
            moved, problems = await _advance(adapter, page)
            blockers += _page_blockers(problems)
            if not moved:
                break
        fields = [f for step in steps for f in step.fields]
        # Answers a person gave for pages this run never reached wait for the next one.
        seen = {f.key for f in fields}
        unreached = [pair for key, pair in (earlier or {}).items() if key not in seen]
        fields += [f for f, _ in unreached]
        sheet = AnswerSheet(
            answers=[a for step in steps for a in step.sheet.answers] + [a for _, a in unreached],
            unanswered=[u for step in steps for u in step.sheet.unanswered],
        )
        report = FillReport(fields=[f for step in steps for f in step.report.fields])
        if reached and not fields and not blockers:
            blockers.append(Blocker(reason="page", detail="found no form to fill in"))
        screenshot = await workspace.screenshot("prepared")
    return _Prepared(adapter.name, fields, sheet, report if steps else None, blockers, screenshot)


async def _prepare_step(
    adapter: Adapter,
    page: Page,
    profile: Profile,
    target: _Target,
    *,
    settings: Settings,
    master: MasterResume | None,
    llm: LLM | None,
    earlier: dict[str, tuple[FormField, Answer]],
) -> _Step:
    """Answer and fill what's on screen: the whole form, or one page of a paged one."""

    async def answer(fields: list[FormField]) -> AnswerSheet:
        mapped = await map_answers(
            fields,
            profile,
            master=master,
            documents=target.documents,
            job=target.job,
            llm=llm,
            model=settings.llm_model_smart,
        )
        return _with_kept_and_earlier(fields, mapped, adapter, earlier)

    # Sections that start empty, like Workday's Work Experience, get an entry for each the resume
    # has before anything is read; one left short is never passed over in silence.
    short = await adapter.add_entries(page, wanted(profile, master))
    sheet = AnswerSheet(answers=[], unanswered=[])

    async def fill(batch: list[FormField]) -> tuple[list[FormField], FillReport]:
        nonlocal sheet
        more = await answer(batch)
        sheet = AnswerSheet(
            answers=[*sheet.answers, *more.answers],
            unanswered=[*sheet.unanswered, *more.unanswered],
        )
        return batch, await adapter.fill(page, more.answers, target.documents, fields=batch)

    fields, report = await _fill_growing(adapter, page, await adapter.fields(page), fill)
    verdict = decide(
        fields,
        sheet,
        min_confidence=settings.apply_min_confidence,
        failed_uploads=report.failed_uploads,
    )
    blockers = [
        Blocker(reason=e.reason, detail=e.detail, field_key=e.field_key) for e in verdict.reasons
    ]
    blockers += [_mismatch(f) for f in report.mismatches if f.kind != "file"]
    blockers += _page_blockers(short)
    # Filling can bring up a CAPTCHA or a sign-in prompt that wasn't there before.
    blockers += await _detected(adapter, page)
    return _Step(fields, sheet, report, blockers)


async def _fill_growing(
    adapter: Adapter,
    page: Page,
    fields: list[FormField],
    fill_batch: Callable[[list[FormField]], Awaitable[tuple[list[FormField], FillReport]]],
) -> tuple[list[FormField], FillReport]:
    """Fill what's there, then each batch of questions that fills brings up."""
    batch, report = await fill_batch(fields)
    filled = list(batch)
    async for grown in _grown(adapter, page, fields):
        batch, more = await fill_batch(grown)
        filled += batch
        report = FillReport(fields=[*report.fields, *more.fields])
    return filled, report


async def _grown(
    adapter: Adapter, page: Page, fields: Sequence[FormField]
) -> AsyncIterator[list[FormField]]:
    """Questions a form adds as it reads what was put in, like the jobs Workday finds on an
    uploaded resume, a batch at a time once the ones before are filled."""
    if not (adapter.steps or adapter.grows):
        return
    known = {f.key for f in fields}
    for _ in range(2):
        grown = [f for f in await adapter.fields(page) if f.key not in known]
        if not grown:
            return
        known |= {f.key for f in grown}
        yield grown


def _with_kept_and_earlier(
    fields: Sequence[FormField],
    mapped: AnswerSheet,
    adapter: Adapter,
    earlier: dict[str, tuple[FormField, Answer]],
) -> AnswerSheet:
    results: dict[str, Answer | Unanswered] = {a.field_key: a for a in mapped.answers}
    results |= {u.field_key: u for u in mapped.unanswered}
    for field in fields:
        before = earlier.get(field.key)
        if before is not None and _same_question(before[0], field):
            results[field.key] = before[1]
        # What the site read off the resume stands where the resume itself says nothing, and
        # gives way where it does: an earlier run's mistake looks the same as the site's read.
        elif (
            adapter.kept(field)
            and field.current_value is not None
            and not isinstance(results.get(field.key), Answer)
        ):
            results[field.key] = Answer(
                field_key=field.key,
                value=field.current_value,
                source="resume",
                confidence=DETERMINISTIC_CONFIDENCE,
                rationale="the site filled this in from the uploaded resume",
            )
    ordered = [results[f.key] for f in fields if f.key in results]
    return AnswerSheet(
        answers=[r for r in ordered if isinstance(r, Answer)],
        unanswered=[r for r in ordered if isinstance(r, Unanswered)],
    )


def _mismatch(fill: FieldFill) -> Blocker:
    # This text goes into failure reasons, events and emails, so it names the field and not
    # the answer; the fill report keeps what the page showed.
    detail = "couldn't be filled in" if fill.error else "the page shows a different value"
    return Blocker(
        reason="fill_mismatch", detail=f"{fill.label}: {detail}", field_key=fill.field_key
    )


def _page_blockers(texts: Iterable[str]) -> list[Blocker]:
    return [Blocker(reason="page", detail=text) for text in texts]


async def _detected(adapter: Adapter, page: Page) -> list[Blocker]:
    return _page_blockers(await adapter.detect_blockers(page))


async def _advance(adapter: Adapter, page: Page) -> tuple[bool, list[str]]:
    """Go to the next page: whether it moved, and what stands in the way (a step that
    failed, or a sign-in or CAPTCHA on the page it reached)."""
    try:
        if not await adapter.next_step(page):
            return False, []
    except StepError as exc:
        return False, [str(exc)]
    return True, await adapter.detect_blockers(page)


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


def _check_edit(field: FormField, value: str | list[str]) -> str | list[str]:
    if field.kind == "file":
        raise InvalidAnswer(f"{field.label}: documents are attached from the resume, not edited")
    if not field.is_choice:
        if not isinstance(value, str):
            raise InvalidAnswer(f"{field.label}: takes text, not a list")
        return value
    if field.kind == "checkbox":
        picked = [value] if isinstance(value, str) else value
        if unknown := [v for v in picked if v not in field.options]:
            raise InvalidAnswer(f"{field.label}: {unknown} aren't among {field.options}")
        return picked
    if not isinstance(value, str) or value not in field.options:
        raise InvalidAnswer(f"{field.label}: {value!r} isn't one of {field.options}")
    return value


async def edit_answers(
    session: AsyncSession, app: Application, edits: Sequence[AnswerEdit], *, actor: str = "human"
) -> PreparedForm:
    """Replace answers on the prepared form before it's approved; choices must be exact options."""
    await session.refresh(app, with_for_update=True)
    if app.status not in EDITABLE:
        raise AnswersLocked(
            f"application {app.id} is {app.status}; answers are fixed once approved"
        )
    form = await get_prepared(session, app.id)
    if form is None:
        raise AnswersLocked(f"application {app.id} has no prepared form")
    fields = {f.key: f for f in form_fields(form)}
    sheet = form_sheet(form)
    answers = {a.field_key: a for a in sheet.answers}
    unanswered = {u.field_key: u for u in sheet.unanswered}
    for edit in edits:
        field = fields.get(edit.field_key)
        if field is None:
            raise InvalidAnswer(f"the form has no field {edit.field_key!r}")
        if edit.value is None:
            answers.pop(field.key, None)
            unanswered[field.key] = Unanswered(field_key=field.key, reason="cleared by a person")
            continue
        answers[field.key] = Answer(
            field_key=field.key,
            value=_check_edit(field, edit.value),
            source="human",
            confidence=1.0,
            rationale="set by a person in review",
        )
        unanswered.pop(field.key, None)
    order = list(fields)
    kept: list[Answer] = sorted(answers.values(), key=lambda a: order.index(a.field_key))
    left: list[Unanswered] = sorted(unanswered.values(), key=lambda u: order.index(u.field_key))
    form.answers = dump_items(kept)
    form.unanswered = dump_items(left)
    form.edited_at = datetime.now(UTC)
    record_event(
        session,
        EntityType.APPLICATION,
        app.id,
        "answers_edited",
        {"fields": [e.field_key for e in edits], "actor": actor},
    )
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


async def _not_ready(
    session: AsyncSession, app: Application, form: PreparedForm, settings: Settings
) -> str | None:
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
    settings: Settings,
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
    if form is None or (problem := await _not_ready(session, app, form, settings)):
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
        form = await _start_submit(session, app, settings=settings, prefs=prefs, now=now)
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


def with_reviewed_options(
    current: Sequence[FormField], reviewed: Sequence[FormField]
) -> list[FormField]:
    """A dropdown slow to show its options on this visit keeps the ones it showed at review.

    An empty list there means the menu didn't open in time, not that the question changed; the
    pick itself still has to find the reviewed option on the page.
    """
    known = {f.key: f for f in reviewed}

    def merged(field: FormField) -> FormField:
        before = known.get(field.key)
        if field.options or before is None or not before.options or before.kind != field.kind:
            return field
        return field.model_copy(
            update={"options": before.options, "option_keys": before.option_keys}
        )

    return [merged(f) for f in current]


def _same_question(a: FormField, b: FormField) -> bool:
    return (a.label, a.kind, a.options) == (b.label, b.kind, b.options)


def _safe_to_leave(field: FormField, filled: set[str]) -> bool:
    # An optional box or dropdown that turned up late ("Save my answers for future
    # applications") goes in as it was; a new text box or a picked default could say something
    # nobody reviewed. A required one misread as optional gets the submit refused by the site,
    # and after that click the window can't take it any more.
    return (
        not field.required
        and field.kind in CHOICE_KINDS
        and not field.current_value
        and field.key not in filled
    )


def _refill_problems(
    stored: Sequence[FormField], current: Sequence[FormField], report: FillReport
) -> list[str]:
    """What keeps the refilled page from being the one that was reviewed.

    Keys can come from a field's position on the page, so the same key holding a different
    question means the answers no longer line up.
    """
    known = {f.key: f for f in stored}
    filled = {f.field_key for f in report.fields}
    problems = [
        f"{f.label}: a new field since the form was prepared"
        for f in current
        if f.key not in known and not _safe_to_leave(f, filled)
    ]
    problems += [
        f"{f.label}: the question changed since the form was reviewed"
        for f in current
        if f.key in known and not _same_question(known[f.key], f)
    ]
    problems += [_mismatch(f).detail for f in report.mismatches]
    return problems


async def _refill_page(
    adapter: Adapter,
    page: Page,
    stored: Sequence[FormField],
    sheet: AnswerSheet,
    documents: Documents,
) -> tuple[list[FormField], FillReport]:
    """Fill what's on screen from the reviewed answers, exactly as they were approved."""
    fields = await adapter.fields(page)
    if not (adapter.steps or adapter.grows):
        current = with_reviewed_options(fields, stored)
        report = await adapter.fill(page, sheet.answers, documents, fields=current, exact=True)
        return current, report

    def on(fields: Sequence[FormField]) -> list[Answer]:
        keys = {f.key for f in fields}
        return [a for a in sheet.answers if a.field_key in keys]

    async def fill(batch: list[FormField]) -> tuple[list[FormField], FillReport]:
        reviewed = with_reviewed_options(batch, stored)
        return reviewed, await adapter.fill(
            page, on(reviewed), documents, fields=reviewed, exact=True
        )

    filled, report = await _fill_growing(adapter, page, fields, fill)
    if adapter.steps:
        return filled, report
    # The whole form is on this one page, so an answer whose question never came up is reported
    # here as not on the page, as it is for a form that doesn't grow.
    keys = {f.key for f in filled}
    left = [a for a in sheet.answers if a.field_key not in keys]
    if left:
        more = await adapter.fill(page, left, documents, fields=filled, exact=True)
        report = FillReport(fields=[*report.fields, *more.fields])
    return filled, report


async def _refill(
    adapter: Adapter,
    page: Page,
    stored: Sequence[FormField],
    sheet: AnswerSheet,
    documents: Documents,
) -> list[str]:
    """Fill every page of the form from the reviewed answers, up to the one that submits, and
    say what keeps it from being the form that was approved."""
    known = {f.key: f for f in stored}
    missing = [f"{known[k].label}: still has no answer" for k in missing_required(stored, sheet)]
    seen: set[str] = set()
    while True:
        try:
            current, report = await _refill_page(adapter, page, stored, sheet, documents)
        except StepError as exc:
            return [*missing, str(exc)]
        seen |= {f.key for f in current} | {f.field_key for f in report.fields}
        problems = _refill_problems(stored, current, report)
        problems += await adapter.detect_blockers(page)
        if problems:
            return missing + problems
        moved, problems = await _advance(adapter, page)
        if problems:
            return missing + problems
        if not moved:
            break
    gone = [
        f"{known[a.field_key].label if a.field_key in known else a.field_key}: "
        "no longer on the form"
        for a in sheet.answers
        if a.field_key not in seen
    ]
    return missing + gone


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
    code_source: CodeSource | None = None,
    verify_source: VerifySource | None = None,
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
