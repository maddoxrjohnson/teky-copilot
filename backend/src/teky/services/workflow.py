import hashlib
import uuid
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any, assert_never
from urllib.parse import urlsplit

from pydantic import BaseModel
from sqlalchemy import ColumnElement, and_, exists, or_, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from teky.config import Settings
from teky.db.models import Application, Event, Job, OutreachDraft, ReviewItem, in_flight
from teky.domain.applications import (
    WITH_A_PERSON,
    ApplicationOutcome,
    ApplicationStatus,
    InterviewKind,
    application_machine,
)
from teky.domain.enums import (
    ApplicationChannel,
    AtsProvider,
    EntityType,
    NotificationKind,
    RatingSource,
    RatingVerdict,
    ReviewKind,
    ReviewStatus,
)
from teky.domain.jobs import aggregator_link
from teky.domain.outreach import OutreachStatus, outreach_machine
from teky.http import is_blocked_host
from teky.ingest.message import GMAIL_HOST
from teky.observability.metrics import (
    APPLICATION_OUTCOMES,
    APPLICATION_TRANSITIONS,
    OUTREACH_TRANSITIONS,
)
from teky.services.events import record_event
from teky.services.jobs import feed_links, lacks_company_link
from teky.services.notifications import notify
from teky.services.ratings import save_rating

APPLICATION_REVIEWS = {
    ApplicationStatus.PENDING_REVIEW: ReviewKind.APPLICATION,
    ApplicationStatus.NEEDS_HUMAN: ReviewKind.NEEDS_HUMAN,
    ApplicationStatus.CAPTCHA: ReviewKind.NEEDS_HUMAN,
}
OUTREACH_REVIEWS = {OutreachStatus.PENDING_REVIEW: ReviewKind.OUTREACH}


class MissingResume(Exception):
    def __init__(self, app: Application) -> None:
        super().__init__(f"application {app.id} has no resume to approve")
        self.app = app


class PracticeApplication(Exception):
    def __init__(self, app: Application) -> None:
        super().__init__(
            f"application {app.id} is a practice run; make it a real application to approve it"
        )
        self.app = app


class NotSubmitted(Exception):
    def __init__(self, app: Application) -> None:
        super().__init__(f"application {app.id} is {app.status}; only submitted ones have outcomes")
        self.app = app


class ReviewAlreadyResolved(Exception):
    def __init__(self, item: ReviewItem) -> None:
        super().__init__(f"review {item.id} is already {item.status}")
        self.item = item


def channel_for(job: Job) -> ApplicationChannel:
    # A confident ATS match, or an apply link to the company's own page, is Teky's to fill
    # whatever system the page runs on. A job only on a board Teky never automates (or only in
    # an email, or a job list's link off an ATS) is applied to there, with the user driving.
    # Needs `sources` loaded.
    if job.ats_provider is AtsProvider.SMARTRECRUITERS or fills_in_chrome_only(job.apply_url):
        return ApplicationChannel.COPILOT
    return ApplicationChannel.ATS if has_form_link(job) else ApplicationChannel.COPILOT


def has_form_link(job: Job) -> bool:
    # Whether the job links to a form at all, whoever's browser can fill it. Needs `sources`.
    return bool(job.ats_job_id) or (company_page(job.apply_url) and not needs_company_link(job))


def fills_in_chrome_only(url: str | None) -> bool:
    # DataDome answers Teky's browser with a CAPTCHA every time.
    host = (urlsplit(url or "").hostname or "").lower().rstrip(".")
    return host == "smartrecruiters.com" or host.endswith(".smartrecruiters.com")


def company_page(url: str | None) -> bool:
    """Whether the apply link leads to a form Teky may fill: not a board, not an email."""
    parts = urlsplit(url or "")
    host = (parts.hostname or "").lower()
    if parts.scheme not in ("http", "https") or not host:
        return False
    return host != GMAIL_HOST and not is_blocked_host(host) and not aggregator_link(url)


def needs_company_link(job: Job) -> bool:
    """Needs `sources` loaded."""
    return lacks_company_link(job.apply_url, feed_links(job.sources), job.ats_job_id)


# ON CONFLICT names the unique index by its predicate, which can't take bound parameters.
_IN_FLIGHT = text(str(in_flight().compile(compile_kwargs={"literal_binds": True})))


class JobClosed(Exception):
    def __init__(self, job: Job) -> None:
        super().__init__("this posting has closed")


async def create_application(
    session: AsyncSession, job: Job, channel: ApplicationChannel, *, practice: bool = False
) -> Application | None:
    """Return None when the job already has a real application on its way. A practice run in
    the way is withdrawn to make room for a real one, never for another practice run."""
    stmt = (
        insert(Application)
        .values(
            job_id=job.id,
            status=ApplicationStatus.DISCOVERED,
            channel=channel,
            practice=practice,
        )
        .on_conflict_do_nothing(index_elements=[Application.job_id], index_where=_IN_FLIGHT)
        .returning(Application)
    )
    app = await session.scalar(stmt)
    if app is None and not practice and await _retire_practice(session, job):
        app = await session.scalar(stmt)
    if app is not None:
        record_event(session, EntityType.APPLICATION, app.id, "created", {"job_id": str(job.id)})
    return app


async def _retire_practice(session: AsyncSession, job: Job) -> bool:
    practice = await session.scalar(
        select(Application)
        .where(Application.job_id == job.id, in_flight(), Application.practice.is_(True))
        .with_for_update()
    )
    if practice is None:
        return False
    # Set directly: the state machine only lets a real application be withdrawn from a few
    # states, and a practice run has nothing at the company to take back.
    src = practice.status
    reason = "replaced by a real application"
    practice.status = ApplicationStatus.WITHDRAWN
    practice.failure_reason = None
    record_event(
        session,
        EntityType.APPLICATION,
        practice.id,
        "replaced_by_real",
        _moved(src, ApplicationStatus.WITHDRAWN, reason, "system"),
    )
    await _sync_review(session, practice.id, None, reason, "system")
    await session.flush()
    return True


def may_auto_apply(*, now: datetime, settings: Settings) -> ColumnElement[bool]:
    """Teky may start an application for this job by itself. Having applied to the role before
    is only a reason to wait, never a reason to stop for good."""
    role = aliased(Job)
    rejected = Application.outcome == ApplicationOutcome.REJECTED
    since = now - timedelta(days=settings.reapply_after_days)
    since_rejection = now - timedelta(days=settings.reapply_after_rejection_days)
    # One the user withdrew holds nothing back: the role is theirs to try again.
    counts = Application.status != ApplicationStatus.WITHDRAWN
    blocking = or_(
        # This very posting already had one. A withdrawn one doesn't count, which covers those
        # shelved for want of a description too.
        and_(Application.job_id == Job.id, counts),
        in_flight(),
        and_(counts, rejected, Application.submitted_at >= since_rejection),
        and_(counts, ~rejected, Application.submitted_at >= since),
        # Turned down in review on an earlier posting of the role, so not straight back.
        and_(
            Application.status == ApplicationStatus.REJECTED,
            Application.submitted_at.is_(None),
            Application.updated_at >= since,
        ),
    )
    return ~exists().where(
        Application.job_id == role.id,
        role.role_key == Job.role_key,
        Application.practice.is_(False),
        blocking,
    )


async def role_applications(session: AsyncSession, role_key: str) -> list[Application]:
    """Every real application to any posting of the role, newest first."""
    rows = await session.scalars(
        select(Application)
        .join(Job, Job.id == Application.job_id)
        .where(Job.role_key == role_key, Application.practice.is_(False))
        .order_by(Application.created_at.desc(), Application.id)
    )
    return list(rows)


# Reasons are shown in the dashboard and in notifications; a full traceback or form dump isn't.
REASON_LIMIT = 1000


def clip(reason: str) -> str:
    if len(reason) <= REASON_LIMIT:
        return reason
    return reason[: REASON_LIMIT - 3] + "..."


async def transition_application(
    session: AsyncSession,
    app: Application,
    to: ApplicationStatus,
    *,
    reason: str | None = None,
    actor: str = "system",
    quiet: bool = False,
) -> Application:
    """`quiet` skips the needs-human email, for a move the user just made themself."""
    reason = reason and clip(reason)
    await _lock(session, app)
    src = app.status
    _check_application(app, to)

    app.status = to
    failing = to is ApplicationStatus.FAILED or to in WITH_A_PERSON
    app.failure_reason = reason if failing else None
    if to is ApplicationStatus.SUBMITTED:
        app.submitted_at = datetime.now(UTC)
        if not app.practice:
            await save_rating(
                session,
                app.job_id,
                verdict=RatingVerdict.YES,
                reason=None,
                source=RatingSource.APPLIED,
                now=app.submitted_at,
            )

    record_event(
        session, EntityType.APPLICATION, app.id, "status_changed", _moved(src, to, reason, actor)
    )
    APPLICATION_TRANSITIONS.labels(src, to).inc()
    await _sync_review(session, app.id, APPLICATION_REVIEWS.get(to), reason, actor)
    if to in WITH_A_PERSON and not quiet and not app.practice:
        # In the same transaction as the move, so the notification exists exactly when it happened.
        # Getting stuck again on the same thing, say after preparing it once more, isn't news.
        digest = hashlib.sha256((reason or "").encode()).hexdigest()[:16]
        payload = {"application_id": str(app.id), "reason": reason, "from": src}
        if to is ApplicationStatus.CAPTCHA:
            payload["status"] = to
        await notify(
            session,
            NotificationKind.NEEDS_HUMAN,
            payload,
            dedupe_key=f"needs-human:{app.id}:{digest}",
        )
    await session.flush()
    return app


async def transition_outreach(
    session: AsyncSession,
    draft: OutreachDraft,
    to: OutreachStatus,
    *,
    reason: str | None = None,
    actor: str = "system",
    at: datetime | None = None,
) -> OutreachDraft:
    reason = reason and clip(reason)
    await _lock(session, draft)
    src = draft.status
    outreach_machine.check(src, to)

    draft.status = to
    if to is OutreachStatus.SENT:
        draft.sent_at = at or datetime.now(UTC)

    record_event(
        session, EntityType.OUTREACH, draft.id, "status_changed", _moved(src, to, reason, actor)
    )
    OUTREACH_TRANSITIONS.labels(to).inc()
    await _sync_review(session, draft.id, OUTREACH_REVIEWS.get(to), reason, actor)
    await session.flush()
    return draft


INTERVIEW_EVENT = "interview"


class InterviewEmail(BaseModel):
    gmail_id: str
    subject: str
    sender: str


async def record_outcome(
    session: AsyncSession,
    app: Application,
    outcome: ApplicationOutcome,
    *,
    note: str | None = None,
    actor: str = "human",
    at: datetime | None = None,
) -> Application:
    """`at` is when the company answered, if not just now: an email's date, say."""
    await _lock(session, app)
    if app.status is not ApplicationStatus.SUBMITTED:
        raise NotSubmitted(app)
    src = app.outcome
    if src is outcome:
        return app
    app.outcome = outcome
    app.outcome_at = None if outcome is ApplicationOutcome.NONE else (at or datetime.now(UTC))
    record_event(
        session,
        EntityType.APPLICATION,
        app.id,
        "outcome_recorded",
        {"from": src, "to": outcome, "note": note, "actor": actor},
    )
    APPLICATION_OUTCOMES.labels(outcome).inc()
    await session.flush()
    return app


async def record_interview(
    session: AsyncSession,
    app: Application,
    kind: InterviewKind,
    *,
    at: datetime | None = None,
    actor: str = "human",
    note: str | None = None,
    email: InterviewEmail | None = None,
) -> bool:
    """One stage of interviewing, like an online assessment or a phone screen; the first one
    moves a waiting application to interviewing. False when that email was recorded already."""
    await _lock(session, app)
    if app.status is not ApplicationStatus.SUBMITTED:
        raise NotSubmitted(app)
    if email is not None:
        seen = await session.scalar(
            select(Event.id).where(
                Event.entity_type == EntityType.APPLICATION,
                Event.entity_id == app.id,
                Event.kind == INTERVIEW_EVENT,
                Event.payload["gmail_id"].astext == email.gmail_id,
            )
        )
        if seen is not None:
            return False
    when = at or datetime.now(UTC)
    if app.outcome is ApplicationOutcome.NONE:
        await record_outcome(
            session, app, ApplicationOutcome.INTERVIEW, note=note, actor=actor, at=when
        )
    record_event(
        session,
        EntityType.APPLICATION,
        app.id,
        INTERVIEW_EVENT,
        {
            "kind": kind,
            "at": when.isoformat(),
            "actor": actor,
            "note": note,
            **(email.model_dump() if email else {}),
        },
    )
    await session.flush()
    return True


async def resolve_review(
    session: AsyncSession,
    item: ReviewItem,
    decision: ReviewStatus,
    *,
    notes: str | None = None,
    actor: str = "human",
) -> ReviewItem:
    if decision not in (ReviewStatus.APPROVED, ReviewStatus.REJECTED):
        raise ValueError(f"a review is approved or rejected, not {decision}")
    approved = decision is ReviewStatus.APPROVED
    # Lock the subject before the item, the same order a plain transition takes them in.
    match item.kind:
        case ReviewKind.APPLICATION | ReviewKind.NEEDS_HUMAN:
            app = await session.get_one(Application, item.subject_id)
            to_app = ApplicationStatus.APPROVED if approved else ApplicationStatus.REJECTED
            await _lock(session, app)
            await _claim(session, item)
            _check_application(app, to_app)
            _close(session, item, decision, actor, notes=notes)
            await transition_application(session, app, to_app, reason=notes, actor=actor)
            # A human reject is a no on the job; it never undoes an applied yes (save_rating).
            if not approved and not app.practice:
                await save_rating(
                    session,
                    app.job_id,
                    verdict=RatingVerdict.NO,
                    reason=notes,
                    source=RatingSource.DISMISSED,
                    now=datetime.now(UTC),
                )
        case ReviewKind.OUTREACH:
            draft = await session.get_one(OutreachDraft, item.subject_id)
            to_draft = OutreachStatus.APPROVED if approved else OutreachStatus.REJECTED
            await _lock(session, draft)
            await _claim(session, item)
            outreach_machine.check(draft.status, to_draft)
            _close(session, item, decision, actor, notes=notes)
            await transition_outreach(session, draft, to_draft, reason=notes, actor=actor)
        case unknown:
            assert_never(unknown)
    return item


def _check_application(app: Application, to: ApplicationStatus) -> None:
    application_machine.check(app.status, to)
    if to is ApplicationStatus.APPROVED and app.resume_version_id is None:
        raise MissingResume(app)
    if to is ApplicationStatus.APPROVED and app.practice:
        raise PracticeApplication(app)


async def _claim(session: AsyncSession, item: ReviewItem) -> None:
    await _lock(session, item)
    if item.status is not ReviewStatus.PENDING:
        raise ReviewAlreadyResolved(item)


def _moved(src: StrEnum, dst: StrEnum, reason: str | None, actor: str) -> dict[str, Any]:
    return {"from": src, "to": dst, "reason": reason, "actor": actor}


async def _lock(session: AsyncSession, obj: Application | OutreachDraft | ReviewItem) -> None:
    # Flush the caller's pending edits so the locking refresh doesn't discard them.
    await session.flush()
    await session.refresh(obj, with_for_update=True)


async def restate_needs_human(session: AsyncSession, app: Application, reason: str) -> None:
    """Change why a needs-human application waits, on the application and its open review
    item, without a new notification: the person is already looking at it."""
    reason = clip(reason)
    app.failure_reason = reason
    pending = await session.scalar(
        select(ReviewItem)
        .where(
            ReviewItem.subject_id == app.id,
            ReviewItem.status == ReviewStatus.PENDING,
            ReviewItem.kind == ReviewKind.NEEDS_HUMAN,
        )
        .with_for_update()
    )
    if pending is not None:
        pending.reason = reason


async def _sync_review(
    session: AsyncSession,
    subject_id: uuid.UUID,
    kind: ReviewKind | None,
    reason: str | None,
    actor: str,
) -> None:
    pending = await session.scalar(
        select(ReviewItem)
        .where(ReviewItem.subject_id == subject_id, ReviewItem.status == ReviewStatus.PENDING)
        .with_for_update()
    )
    if pending is not None:
        if pending.kind is kind:
            return
        _close(session, pending, ReviewStatus.DISMISSED, actor)
        await session.flush()
    if kind is None:
        return

    item = ReviewItem(id=uuid.uuid4(), kind=kind, subject_id=subject_id, reason=reason)
    session.add(item)
    record_event(
        session,
        EntityType.REVIEW_ITEM,
        item.id,
        "opened",
        {"kind": kind, "subject_id": str(subject_id)},
    )


def _close(
    session: AsyncSession,
    item: ReviewItem,
    status: ReviewStatus,
    actor: str,
    *,
    notes: str | None = None,
) -> None:
    item.status = status
    item.resolved_at = datetime.now(UTC)
    if notes is not None:
        item.notes = notes
    record_event(
        session, EntityType.REVIEW_ITEM, item.id, "resolved", {"status": status, "actor": actor}
    )
