import uuid
from collections.abc import Sequence

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from teky.config import Settings
from teky.db.models import (
    Application,
    Company,
    Contact,
    Job,
    OutreachDraft,
    ResumeVersion,
    ReviewItem,
)
from teky.domain.enums import ContactKind, EmailStatus, EntityType, OutreachChannel, ReviewStatus
from teky.domain.outreach import OutreachKind, OutreachStatus, channel_for
from teky.llm.base import LLM
from teky.network.drafting import (
    Brief,
    DraftResult,
    Earlier,
    Recipient,
    Writing,
    check_draft,
    write_outreach,
)
from teky.resume.models import MasterResume
from teky.resume.verify import squash_spaces
from teky.services.contacts import candidate_school
from teky.services.events import record_event
from teky.services.outreach.base import EDITABLE, CannotDraft, DraftLocked
from teky.services.workflow import clip, transition_outreach


def _shared_school(contact: Contact, kind: OutreachKind, school: str | None) -> str | None:
    if school is None:
        return None
    if kind is OutreachKind.ALUMNI_EMAIL or contact.alumni or contact.kind is ContactKind.ALUMNI:
        return school
    about = f"{contact.title or ''} {contact.notes or ''}".casefold()
    return school if school.casefold() in about else None


async def _brief(
    session: AsyncSession,
    contact: Contact,
    kind: OutreachKind,
    *,
    app: Application | None,
    master: MasterResume,
    settings: Settings,
    earlier: Earlier | None = None,
) -> Brief:
    company = await session.get_one(Company, contact.company_id)
    title, description, company_name, focus = "", None, company.name, []
    if app is not None:
        job = await session.get_one(Job, app.job_id)
        job_company = await session.get_one(Company, job.company_id)
        title, description, company_name = job.title, job.description, job_company.name
        if app.resume_version_id is not None:
            version = await session.get_one(ResumeVersion, app.resume_version_id)
            focus = list(version.source_fact_ids)
    return Brief(
        kind=kind,
        job_title=title,
        company=company_name,
        description=description,
        recipient=Recipient(contact.full_name, contact.title, contact.kind, company.name),
        candidate_name=master.contact.name,
        shared_school=_shared_school(contact, kind, candidate_school(settings, master)),
        focus_fact_ids=focus,
        earlier=earlier,
    )


def _check_reachable(contact: Contact, kind: OutreachKind) -> None:
    if channel_for(kind) is OutreachChannel.LINKEDIN:
        if not contact.linkedin_url:
            # The extension inserts drafts on the person's profile page; without one it has
            # nowhere to go.
            raise CannotDraft(f"{contact.full_name} has no LinkedIn profile on file")
        return
    if not contact.email:
        raise CannotDraft(f"{contact.full_name} has no email address")
    if contact.email_status is EmailStatus.INVALID:
        raise CannotDraft(f"{contact.email} is marked invalid (it bounced or failed a check)")


def _summary(violations: Sequence[str]) -> str:
    # Also a review item's reason, which isn't set through a transition.
    return clip(f"check before sending: {'; '.join(violations)}")


async def _check_draftable(
    session: AsyncSession, app: Application, contact: Contact, kind: OutreachKind
) -> None:
    if kind is OutreachKind.FOLLOW_UP_EMAIL:
        raise CannotDraft("follow-ups are drafted by Teky once a sent email goes unanswered")
    if kind is OutreachKind.CHECK_IN_EMAIL:
        raise CannotDraft("check-ins are drafted by Teky on the day the contact gave")
    job = await session.get_one(Job, app.job_id)
    if contact.company_id != job.company_id:
        raise CannotDraft(f"{contact.full_name} doesn't work at this job's company")
    _check_reachable(contact, kind)


def _new_draft(
    application_id: uuid.UUID | None, contact: Contact, kind: OutreachKind
) -> OutreachDraft:
    draft = OutreachDraft(
        contact_id=contact.id, application_id=application_id, channel=channel_for(kind), kind=kind
    )
    _address(draft, contact)
    return draft


async def draft_outside_transaction(
    sessionmaker: async_sessionmaker[AsyncSession],
    application_id: uuid.UUID,
    contact_id: uuid.UUID,
    kind: OutreachKind,
    *,
    llm: LLM,
    master: MasterResume,
    settings: Settings,
    note_chars: int,
    event: tuple[str, dict[str, object]] | None = None,
) -> uuid.UUID:
    # The smart model can take a minute, and no transaction or row lock waits on it.
    async with sessionmaker() as session:
        app = await session.get_one(Application, application_id)
        contact = await session.get_one(Contact, contact_id)
        await _check_draftable(session, app, contact, kind)
        brief = await _brief(session, contact, kind, app=app, master=master, settings=settings)
    result = await _write(llm, master, brief, settings, note_chars)
    async with sessionmaker() as session, session.begin():
        app = await session.get_one(Application, application_id)
        contact = await session.get_one(Contact, contact_id, with_for_update=True)
        # The contact may have changed (a bounce, an edit) while the model was writing.
        await _check_draftable(session, app, contact, kind)
        draft = await _store(session, _new_draft(app.id, contact, kind), result)
        if event is not None:
            record_event(session, EntityType.OUTREACH, draft.id, event[0], event[1])
        return draft.id


async def _write(
    llm: LLM, master: MasterResume, brief: Brief, settings: Settings, note_chars: int
) -> DraftResult:
    return await write_outreach(
        llm, master, brief, model=settings.llm_model_smart, note_chars=note_chars
    )


def _address(draft: OutreachDraft, contact: Contact) -> None:
    if draft.channel is OutreachChannel.EMAIL:
        draft.to_email, draft.to_name = contact.email, contact.full_name


async def _store(session: AsyncSession, draft: OutreachDraft, result: DraftResult) -> OutreachDraft:
    draft.subject = result.subject
    draft.body = result.body
    draft.fact_ids = result.fact_ids
    draft.violations = result.violations
    if draft.id is None:
        session.add(draft)
    await session.flush()
    record_event(
        session,
        EntityType.OUTREACH,
        draft.id,
        "drafted",
        {
            "kind": draft.kind,
            "attempts": result.attempts,
            "fact_ids": result.fact_ids,
            "violations": result.violations,
        },
    )
    reason = _summary(result.violations) if result.violations else None
    return await transition_outreach(session, draft, OutreachStatus.PENDING_REVIEW, reason=reason)


async def edit_draft(
    session: AsyncSession,
    draft: OutreachDraft,
    *,
    subject: str | None,
    body: str | None,
    master: MasterResume,
    settings: Settings,
    note_chars: int,
    actor: str = "human",
) -> OutreachDraft:
    await session.refresh(draft, with_for_update=True)
    if draft.status not in EDITABLE:
        raise DraftLocked(f"outreach draft {draft.id} is {draft.status} and can't be edited")
    contact = await session.get_one(Contact, draft.contact_id)
    changed = []
    # A follow-up keeps the thread's subject; Gmail starts a new thread when it differs.
    follow_up = draft.kind is OutreachKind.FOLLOW_UP_EMAIL
    if subject is not None and subject != draft.subject and not follow_up:
        draft.subject = squash_spaces(subject) or None
        changed.append("subject")
    if body is not None and body != draft.body:
        draft.body = body.strip()
        changed.append("body")
    email = draft.channel is OutreachChannel.EMAIL
    current = (contact.email or "").casefold()
    if email and not follow_up and (draft.to_email or "").casefold() != current:
        # The reviewer is looking at it again, so it can take the contact's current address.
        _address(draft, contact)
        changed.append("to_email")
    if not changed:
        return draft

    app = await session.get(Application, draft.application_id) if draft.application_id else None
    kind = draft.kind or (
        OutreachKind.LINKEDIN_MESSAGE
        if draft.channel is OutreachChannel.LINKEDIN
        else OutreachKind.RECRUITER_EMAIL
    )
    earlier = await _earlier(session, draft)
    brief = await _brief(
        session, contact, kind, app=app, master=master, settings=settings, earlier=earlier
    )
    writing = Writing(subject=draft.subject, body=draft.body, fact_ids=list(draft.fact_ids))
    draft.violations = check_draft(master, brief, writing, note_chars=note_chars)
    record_event(
        session,
        EntityType.OUTREACH,
        draft.id,
        "edited",
        {"fields": changed, "violations": draft.violations, "actor": actor},
    )
    item = await session.scalar(
        select(ReviewItem).where(
            ReviewItem.subject_id == draft.id, ReviewItem.status == ReviewStatus.PENDING
        )
    )
    if item is not None:
        item.reason = _summary(draft.violations) if draft.violations else None
    await session.flush()
    return draft


async def _earlier(session: AsyncSession, draft: OutreachDraft) -> Earlier | None:
    if draft.follow_up_of_id is None:
        return None
    original = await session.get_one(OutreachDraft, draft.follow_up_of_id)
    return Earlier(original.subject, original.body)
