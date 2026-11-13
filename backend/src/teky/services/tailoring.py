import asyncio
import hashlib
import uuid
from dataclasses import dataclass
from pathlib import Path

import structlog
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from teky.config import Settings
from teky.db.models import Application, Company, Event, Job, ResumeVersion
from teky.domain.applications import TAILORABLE, ApplicationStatus, application_machine
from teky.domain.enums import ApplicationChannel, EntityType, ResumeMode
from teky.domain.jobs import usable_description
from teky.domain.state import InvalidTransition
from teky.llm.base import LLM, LLMError
from teky.preferences import PreferencesError, load_preferences
from teky.queue import JobQueue, enqueue_prepare
from teky.resume.compiler import CompileError, Compiler
from teky.resume.fit import FitError, FitResult, ensure_fits_one_page
from teky.resume.importer import original_pdf
from teky.resume.models import BulletOutcome, MasterResume, TailoredBullet, TailoredSnapshot
from teky.resume.pdf import extract_text, missing_bullets
from teky.resume.tailor import TailorError, TailorResult, tailor_resume
from teky.services.descriptions import shelve
from teky.services.events import record_event
from teky.services.workflow import transition_application

log = structlog.get_logger()


@dataclass(frozen=True, slots=True)
class _Posting:
    job_id: uuid.UUID
    title: str
    company: str
    description: str


class _GaveUp(Exception):
    def __init__(self, reason: str, log_tail: str = "") -> None:
        super().__init__(reason)
        self.reason = reason
        self.log_tail = log_tail


async def tailor_application(
    sessionmaker: async_sessionmaker[AsyncSession],
    application_id: uuid.UUID,
    *,
    llm: LLM,
    master: MasterResume,
    settings: Settings,
    queue: JobQueue | None = None,
) -> ResumeVersion | None:
    """Return the new resume once the application has it, else None.

    A copilot application goes straight to review. An ATS one stops at tailored, and its form
    is prepared next (queued here when there's a queue), so review sees the filled-in form.
    The LLM calls and compiles take minutes, so they run with no transaction open.
    """
    async with sessionmaker() as session, session.begin():
        app = await session.get_one(Application, application_id)
        if app.status not in TAILORABLE:
            raise InvalidTransition(app.status, ApplicationStatus.TAILORED)
        job = await session.get_one(Job, app.job_id)
        company = await session.get_one(Company, job.company_id)
        if not usable_description(job.description):
            # Ingestion only applies to described jobs, so this is one made by hand or from
            # before that. It isn't the user's problem to solve: it waits for a description.
            await _no_description(session, app, job)
            return None
        assert job.description is not None
        posting = _Posting(job.id, job.title, company.name, job.description)

    try:
        async with asyncio.timeout(settings.tailor_deadline):
            result, fit, missing = await _tailor(posting, llm=llm, master=master, settings=settings)
    except Exception as exc:
        failure = _explain(exc, settings)
        if failure is not exc:
            log.exception("tailoring.crashed", application_id=str(application_id))
        async with sessionmaker() as session, session.begin():
            app = await session.get_one(Application, application_id, with_for_update=True)
            await _give_up(session, app, failure.reason, log_tail=failure.log_tail)
        return None

    async with sessionmaker() as session, session.begin():
        app = await session.get_one(Application, application_id, with_for_update=True)
        if effective_mode(app, settings) is ResumeMode.AS_IS:
            # Switched while tailoring ran, when queueing the switch found this run in the way.
            advanced = await _attach(session, app, settings)
        else:
            version = await store_resume(
                session, app, master=master, result=result, fit=fit, missing=missing
            )
            advanced = await _advance(session, app, version, missing)
        prepare = app.status is ApplicationStatus.TAILORED
    # Queued only once committed, so the prepare job finds the application tailored.
    if advanced is not None and prepare and queue is not None:
        await enqueue_prepare(queue, application_id)
    return advanced


def preferred_mode(settings: Settings) -> ResumeMode:
    # Without readable preferences Teky tailors, as it always has.
    try:
        return ResumeMode(load_preferences(settings.preferences_path).resume_mode)
    except PreferencesError:
        return ResumeMode.TAILORED


def effective_mode(app: Application, settings: Settings) -> ResumeMode:
    return app.resume_mode or preferred_mode(settings)


async def resume_mode(
    sessionmaker: async_sessionmaker[AsyncSession], application_id: uuid.UUID, settings: Settings
) -> ResumeMode:
    async with sessionmaker() as session:
        return effective_mode(await session.get_one(Application, application_id), settings)


async def attach_original(
    sessionmaker: async_sessionmaker[AsyncSession],
    application_id: uuid.UUID,
    *,
    settings: Settings,
    queue: JobQueue | None = None,
) -> ResumeVersion | None:
    """Give the application the PDF the user uploaded, unchanged, and move it on the way
    tailoring would. None, with the application left waiting, when nothing was uploaded."""
    async with sessionmaker() as session, session.begin():
        app = await session.get_one(Application, application_id, with_for_update=True)
        if app.status not in TAILORABLE:
            raise InvalidTransition(app.status, ApplicationStatus.TAILORED)
        advanced = await _attach(session, app, settings)
        prepare = app.status is ApplicationStatus.TAILORED
    if advanced is not None and prepare and queue is not None:
        await enqueue_prepare(queue, application_id)
    return advanced


NO_UPLOAD = "no resume uploaded yet: upload one in Settings"


async def _attach(
    session: AsyncSession, app: Application, settings: Settings
) -> ResumeVersion | None:
    try:
        # The demo's resume folder is the real one, which may hold someone's upload.
        if settings.demo:
            raise FileNotFoundError(original_pdf(settings))
        pdf = await asyncio.to_thread(_keep_original, settings)
    except FileNotFoundError:
        log.warning("tailoring.no_original", application_id=str(app.id))
        await _skip(session, app, NO_UPLOAD)
        return None
    version = ResumeVersion(
        job_id=app.job_id,
        tex_source="",
        pdf_path=str(pdf),
        source_fact_ids=[],
        verified=True,
        tailored=None,
        original=True,
    )
    session.add(version)
    await session.flush()
    record_event(
        session,
        EntityType.APPLICATION,
        app.id,
        "resume_attached",
        {"resume_version_id": str(version.id), "original": True},
    )
    return await _advance(session, app, version, [])


async def _skip(session: AsyncSession, app: Application, reason: str) -> None:
    # Ingestion queues every matched application again each run; one note of why it waits is enough.
    newest = await session.scalar(
        select(Event)
        .where(Event.entity_type == EntityType.APPLICATION, Event.entity_id == app.id)
        .order_by(Event.id.desc())
        .limit(1)
    )
    if (
        newest is not None
        and newest.kind == "tailoring_skipped"
        and newest.payload == {"reason": reason}
    ):
        return
    record_event(session, EntityType.APPLICATION, app.id, "tailoring_skipped", {"reason": reason})


def _keep_original(settings: Settings) -> Path:
    # A copy named by its bytes, so a later upload never changes what an earlier application
    # sent, and the same upload is only stored once.
    data = original_pdf(settings).read_bytes()
    target = settings.artifacts_dir / "resumes" / f"original-{hashlib.sha256(data).hexdigest()}.pdf"
    if not target.exists():
        target.parent.mkdir(parents=True, exist_ok=True)
        partial = target.with_name(f"{target.name}.{uuid.uuid4().hex}.part")
        partial.write_bytes(data)
        partial.replace(target)
    return target


async def store_resume(
    session: AsyncSession,
    app: Application,
    *,
    master: MasterResume,
    result: TailorResult,
    fit: FitResult,
    missing: list[TailoredBullet],
) -> ResumeVersion:
    """Record the tailored resume and its report; moving the application is the caller's job."""
    version = ResumeVersion(
        job_id=app.job_id,
        tex_source=fit.tex,
        pdf_path=str(fit.pdf_path),
        source_fact_ids=fit.tailored.source_fact_ids,
        # Every rewrite left on the page passed both guard layers where it sits, so what is
        # left to verify is that an ATS can read every bullet back.
        verified=not missing,
        tailored=tailored_snapshot(master, result, fit).model_dump(mode="json"),
    )
    session.add(version)
    await session.flush()
    report = _report(version, result, fit, missing)
    record_event(session, EntityType.APPLICATION, app.id, "resume_tailored", report)
    return version


async def _tailor(
    posting: _Posting, *, llm: LLM, master: MasterResume, settings: Settings
) -> tuple[TailorResult, FitResult, list[TailoredBullet]]:
    try:
        result = await tailor_resume(
            llm,
            master,
            job_id=posting.job_id,
            title=posting.title,
            company=posting.company,
            description=posting.description,
            smart_model=settings.llm_model_smart,
            fast_model=settings.llm_model_fast,
        )
        fit = await ensure_fits_one_page(
            master, result.tailored, settings.resume_template, Compiler.from_settings(settings)
        )
    except (LLMError, TailorError) as exc:
        raise _GaveUp(f"tailoring failed: {exc}") from exc
    except CompileError as exc:
        raise _GaveUp(f"the tailored resume did not compile: {exc.message}", exc.log_tail) from exc
    except FitError as exc:
        raise _GaveUp(f"the tailored resume does not fit on one page: {exc}") from exc
    pdf_text = await asyncio.to_thread(extract_text, fit.pdf_path)
    return result, fit, missing_bullets(pdf_text, fit.tailored.bullets)


def _explain(exc: Exception, settings: Settings) -> _GaveUp:
    if isinstance(exc, _GaveUp):
        return exc
    if isinstance(exc, TimeoutError):
        return _GaveUp(f"tailoring took longer than {settings.tailor_deadline:g}s")
    return _GaveUp(f"tailoring crashed: {type(exc).__name__}: {exc}")


async def _advance(
    session: AsyncSession,
    app: Application,
    version: ResumeVersion,
    missing: list[TailoredBullet],
) -> ResumeVersion | None:
    if app.status not in TAILORABLE:
        await _give_up(session, app, f"the application moved to {app.status} while tailoring")
        return None
    if missing:
        # A resume already in review stays up; the unreadable one is only kept for the record.
        if app.status is not ApplicationStatus.PENDING_REVIEW:
            app.resume_version_id = version.id
        await _give_up(session, app, f"{len(missing)} bullets can't be read back from the PDF text")
        return None

    app.resume_version_id = version.id
    await transition_application(session, app, ApplicationStatus.TAILORED)
    if app.channel is ApplicationChannel.COPILOT:
        await transition_application(session, app, ApplicationStatus.PENDING_REVIEW)
    log.info("tailoring.done", application_id=str(app.id), resume_version_id=str(version.id))
    return version


def _report(
    version: ResumeVersion, result: TailorResult, fit: FitResult, missing: list[TailoredBullet]
) -> dict[str, object]:
    return {
        "resume_version_id": str(version.id),
        "verified": version.verified,
        "attempts": result.attempts,
        "rewritten": result.rewritten,
        "reverted": result.reverted,
        "violations": [
            {"fact_id": v.fact_id, "kind": v.kind, "detail": v.detail} for v in result.violations
        ],
        "dropped_fact_ids": fit.dropped_fact_ids,
        "dropped_entry_ids": fit.dropped_entry_ids,
        "dropped_sections": fit.dropped_sections,
        "missing_from_pdf": [bullet.fact_id for bullet in missing],
    }


def tailored_snapshot(
    master: MasterResume, result: TailorResult, fit: FitResult
) -> TailoredSnapshot:
    reasons: dict[str, list[str]] = {}
    for violation in result.violations:
        if violation.fact_id in result.reverted:
            reasons.setdefault(violation.fact_id, []).append(
                f"{violation.kind}: {violation.detail}"
            )
    rewritten = set(result.rewritten)
    reverted = set(result.reverted)
    bullets = [
        BulletOutcome(
            entry_id=entry.entry_id,
            fact_id=bullet.fact_id,
            text=bullet.text,
            fact_text=master.facts[bullet.fact_id].text,
            rewritten=bullet.fact_id in rewritten,
            fallback_reason=(
                "; ".join(reasons.get(bullet.fact_id, ["the rewrite was not approved"]))
                if bullet.fact_id in reverted
                else None
            ),
        )
        for entry in fit.tailored.entries
        for bullet in entry.bullets
    ]
    return TailoredSnapshot(
        resume=fit.tailored,
        bullets=bullets,
        dropped_fact_ids=fit.dropped_fact_ids,
        dropped_entry_ids=fit.dropped_entry_ids,
        dropped_sections=fit.dropped_sections,
    )


async def _no_description(session: AsyncSession, app: Application, job: Job) -> None:
    log.warning("tailoring.no_description", application_id=str(app.id), job_id=str(job.id))
    if application_machine.can(app.status, ApplicationStatus.WITHDRAWN):
        reason = "withdrawn: the job has no description to tailor against yet"
        await shelve(session, app, job, reason, actor="tailor")
    else:
        record_event(
            session,
            EntityType.APPLICATION,
            app.id,
            "tailoring_skipped",
            {"reason": "no description"},
        )


async def _give_up(
    session: AsyncSession, app: Application, reason: str, *, log_tail: str = ""
) -> None:
    log.warning("tailoring.failed", application_id=str(app.id), reason=reason)
    record_event(
        session,
        EntityType.APPLICATION,
        app.id,
        "tailoring_failed",
        {"reason": reason, "log_tail": log_tail},
    )
    # In review the current resume stays up for the reviewer, and needs_human already waits.
    # One that moved on meanwhile, say approved or being submitted, goes on with the resume it has.
    if (
        app.status in TAILORABLE
        and app.status is not ApplicationStatus.PENDING_REVIEW
        and application_machine.can(app.status, ApplicationStatus.NEEDS_HUMAN)
    ):
        await transition_application(session, app, ApplicationStatus.NEEDS_HUMAN, reason=reason)
    else:
        await session.flush()
