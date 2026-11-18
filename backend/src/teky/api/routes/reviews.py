import uuid
from collections.abc import Sequence

from fastapi import APIRouter
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from teky.api.deps import QueueDep, SessionDep, SettingsDep
from teky.api.errors import get_or_404
from teky.api.pagination import Limit, Offset, paginate
from teky.api.schemas.common import Page
from teky.api.schemas.reviews import (
    ApplicationSubject,
    FormSummary,
    OutreachSubject,
    ReviewDecision,
    ReviewItemOut,
    ReviewSubject,
)
from teky.config import Settings
from teky.db.models import (
    Application,
    Company,
    Contact,
    Job,
    OutreachDraft,
    PreparedForm,
    ReviewItem,
)
from teky.domain.applications import ApplicationStatus
from teky.domain.enums import (
    ApplicationChannel,
    EntityType,
    OutreachChannel,
    ReviewKind,
    ReviewStatus,
)
from teky.preferences import load_preferences
from teky.queue import enqueue_submit
from teky.services.applying import form_fields, form_sheet, missing_required
from teky.services.events import record_event
from teky.services.outreach import (
    GmailSendBlocked,
    OutreachError,
    UnacknowledgedWarnings,
    address_problem,
    approval_warnings,
    schedule_email,
    send_blocker,
)
from teky.services.workflow import resolve_review

router = APIRouter(prefix="/review-items", tags=["review-items"])


@router.get("")
async def list_review_items(
    session: SessionDep,
    settings: SettingsDep,
    *,
    status: ReviewStatus = ReviewStatus.PENDING,
    kind: ReviewKind | None = None,
    subject_id: uuid.UUID | None = None,
    limit: Limit = 50,
    offset: Offset = 0,
) -> Page[ReviewItemOut]:
    stmt = (
        select(ReviewItem)
        .where(ReviewItem.status == status)
        .order_by(ReviewItem.created_at, ReviewItem.id)
    )
    if kind is not None:
        stmt = stmt.where(ReviewItem.kind == kind)
    if subject_id is not None:
        stmt = stmt.where(ReviewItem.subject_id == subject_id)
    else:
        # Practice runs wait on their own application page, not in the user's queue.
        stmt = stmt.where(
            ReviewItem.subject_id.not_in(
                select(Application.id).where(Application.practice.is_(True))
            )
        )
    page = await paginate(session, stmt, ReviewItemOut, limit, offset)
    await _attach_subjects(session, page.items, settings)
    return page


@router.get("/{item_id}")
async def get_review_item(
    session: SessionDep, settings: SettingsDep, item_id: uuid.UUID
) -> ReviewItemOut:
    item = await get_or_404(session, ReviewItem, item_id)
    return await _out(session, item, settings)


async def _decide(
    session: SessionDep,
    settings: Settings,
    item_id: uuid.UUID,
    decision: ReviewStatus,
    body: ReviewDecision | None,
) -> ReviewItemOut:
    item = await get_or_404(session, ReviewItem, item_id)
    notes = body.notes if body else None
    reviewed = await resolve_review(session, item, decision, notes=notes)
    return await _out(session, reviewed, settings)


@router.post("/{item_id}/approve")
async def approve(
    session: SessionDep,
    queue: QueueDep,
    settings: SettingsDep,
    item_id: uuid.UUID,
    body: ReviewDecision | None = None,
) -> ReviewItemOut:
    """Approving an ATS application also queues its submit; approving an email gives it a send
    time in working hours."""
    item = await get_or_404(session, ReviewItem, item_id)
    draft = None
    if item.kind is ReviewKind.OUTREACH:
        draft = await get_or_404(session, OutreachDraft, item.subject_id)
    prefs = None
    if draft is not None and draft.channel is OutreachChannel.EMAIL:
        if item.status is ReviewStatus.PENDING:
            # Checked first, so an email is never approved into a state it can't leave.
            if blocker := await send_blocker(session):
                raise GmailSendBlocked(blocker)
            await _check_email(session, draft, body)
        prefs = load_preferences(settings.preferences_path)
    out = await _decide(session, settings, item_id, ReviewStatus.APPROVED, body)
    if draft is not None and prefs is not None:
        await schedule_email(session, draft, prefs=prefs)
        return await _out(session, item, settings)
    if out.kind is not ReviewKind.OUTREACH:
        app = await session.get_one(Application, out.subject_id)
        if app.channel is ApplicationChannel.ATS and app.status is ApplicationStatus.APPROVED:
            app.submit_live = bool(body and body.submit_for_real)
            if app.submit_live:
                record_event(session, EntityType.APPLICATION, app.id, "submit_for_real", {})
            # The submit job must find the approval, so it's committed before queueing.
            await session.commit()
            await enqueue_submit(queue, app.id)
    return out


def _email_blocker(draft: OutreachDraft, contact: Contact) -> str | None:
    if draft.channel is not OutreachChannel.EMAIL:
        return None
    if problem := address_problem(draft, contact):
        return f"Can't send yet: {problem}. Open it to fix that."
    if approval_warnings(draft, contact):
        return "Has warnings to acknowledge. Open it to approve."
    return None


async def _check_email(
    session: AsyncSession, draft: OutreachDraft, body: ReviewDecision | None
) -> None:
    contact = await session.get_one(Contact, draft.contact_id)
    if problem := address_problem(draft, contact):
        raise OutreachError(f"{problem}; save the draft again to review the new address")
    warnings = approval_warnings(draft, contact)
    if warnings and not (body and body.acknowledge_warnings):
        # One click shouldn't send a flagged claim or a shaky guess from the user's own Gmail.
        raise UnacknowledgedWarnings(warnings)


@router.post("/{item_id}/reject")
async def reject(
    session: SessionDep,
    settings: SettingsDep,
    item_id: uuid.UUID,
    body: ReviewDecision | None = None,
) -> ReviewItemOut:
    return await _decide(session, settings, item_id, ReviewStatus.REJECTED, body)


async def _out(session: AsyncSession, item: ReviewItem, settings: Settings) -> ReviewItemOut:
    out = ReviewItemOut.model_validate(item)
    await _attach_subjects(session, [out], settings)
    return out


async def _attach_subjects(
    session: AsyncSession, items: Sequence[ReviewItemOut], settings: Settings
) -> None:
    # One query per kind of subject, however many items the page holds.
    app_ids = [i.subject_id for i in items if i.kind is not ReviewKind.OUTREACH]
    draft_ids = [i.subject_id for i in items if i.kind is ReviewKind.OUTREACH]
    subjects: dict[uuid.UUID, ReviewSubject] = {}
    if app_ids:
        rows = await session.execute(
            select(Application, Job.title, Job.fit_score, Company.name, PreparedForm)
            .join(Job, Application.job_id == Job.id)
            .join(Company, Job.company_id == Company.id)
            .outerjoin(PreparedForm, PreparedForm.application_id == Application.id)
            .where(Application.id.in_(app_ids))
        )
        for app, title, fit_score, company, form in rows:
            subjects[app.id] = ApplicationSubject(
                type="application",
                application_id=app.id,
                job_id=app.job_id,
                job_title=title,
                company_name=company,
                channel=app.channel,
                fit_score=fit_score,
                status=app.status,
                resume_version_id=app.resume_version_id,
                form=_form_summary(form, settings.apply_min_confidence),
            )
    if draft_ids:
        draft_rows = await session.execute(
            select(OutreachDraft, Contact, Company.name)
            .join(Contact, OutreachDraft.contact_id == Contact.id)
            .join(Company, Contact.company_id == Company.id)
            .where(OutreachDraft.id.in_(draft_ids))
        )
        for draft, contact, company in draft_rows:
            subjects[draft.id] = OutreachSubject(
                type="outreach",
                draft_id=draft.id,
                contact_id=draft.contact_id,
                contact_name=contact.full_name,
                company_name=company,
                channel=draft.channel,
                subject=draft.subject,
                to_email=draft.to_email,
                status=draft.status,
                approval_blocker=_email_blocker(draft, contact),
            )
    for item in items:
        item.subject = subjects.get(item.subject_id)


def _form_summary(form: PreparedForm | None, min_confidence: float) -> FormSummary | None:
    if form is None:
        return None
    sheet = form_sheet(form)
    return FormSummary(
        prepared_at=form.prepared_at,
        blockers=len(form.blockers),
        missing_required=len(missing_required(form_fields(form), sheet)),
        to_check=sum(
            1 for a in sheet.answers if a.source != "human" and a.confidence < min_confidence
        ),
    )
