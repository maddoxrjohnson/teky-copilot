"""The browser extension's side of Teky, for jobs that only exist on LinkedIn, Handshake or Indeed.

Teky never visits those sites. The user opens the form in their own browser and the extension
fills it from an approved application; the user clicks submit and tells Teky they did. Matching
a page to an application uses only the URL and text the extension sends.
"""

import base64
import hashlib
import json
import re
import secrets
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlsplit

import structlog
from rapidfuzz import fuzz
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from teky.apply.answers import map_answers
from teky.apply.form import FormField
from teky.apply.profile import load_profile
from teky.apply.sheet import Answer, AnswerSheet, Documents, JobContext, Unanswered, norm
from teky.config import Settings, secret_value
from teky.db.models import (
    Application,
    Contact,
    CopilotPairing,
    Event,
    Job,
    OutreachDraft,
    PreparedForm,
    ResumeVersion,
    ReviewItem,
)
from teky.domain.applications import WITH_A_PERSON, ApplicationStatus
from teky.domain.enums import (
    ApplicationChannel,
    EntityType,
    JobSource,
    OutreachChannel,
    ReviewStatus,
)
from teky.domain.jobs import normalize_company_name, normalize_text
from teky.domain.outreach import OutreachStatus
from teky.ingest.parsers import hiringcafe
from teky.llm.base import LLM, LLMError
from teky.preferences import travel_stance
from teky.resume.models import load_master
from teky.services.applying import (
    captcha_held,
    dump_items,
    form_fields,
    form_sheet,
    get_prepared,
)
from teky.services.artifact_paths import local_resume_pdf
from teky.services.descriptions import waiting_for_description
from teky.services.events import record_event
from teky.services.jobs import every_office
from teky.services.workflow import (
    fills_in_chrome_only,
    transition_application,
    transition_outreach,
)

log = structlog.get_logger()

# LinkedIn cuts a connection request's note off at this many characters.
NOTE_LIMIT = 300
BOARDS = frozenset({JobSource.LINKEDIN, JobSource.HANDSHAKE, JobSource.INDEED})
# Both the title and the company must be at least this close for a match without a job id.
FUZZY_MIN = 0.85
# Text alone can't tell two postings of the same role apart the way a job id can.
FUZZY_MAX_CONFIDENCE = 0.9
# "Last used" only needs to be about right. Writing it on every request would have each
# request with the token wait on the pairing's row until the one before it commits.
LAST_USED_EVERY = timedelta(minutes=1)

_LINKEDIN_VIEW = re.compile(r"/jobs/view/(?:[^/]*-)?(\d+)(?:/|$)")
_HANDSHAKE_JOB = re.compile(r"/(?:jobs|job-search)/(\d+)(?:/|$)")
_INDEED_KEY = re.compile(r"^[0-9a-f]{16}$")
_DIGITS = re.compile(r"^\d+$")
# The extension sends its manifest version on every request.
VERSION_HEADER = "X-Teky-Copilot-Version"
_VERSION = re.compile(r"[0-9]+(?:\.[0-9]+)*")

ListingKey = tuple[JobSource, str]


class NotQueued(Exception):
    """The application or draft isn't one the user has approved for the extension to fill."""


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


async def create_pairing(session: AsyncSession, label: str | None) -> tuple[CopilotPairing, str]:
    token = secrets.token_urlsafe(32)
    pairing = CopilotPairing(id=uuid.uuid4(), token_hash=hash_token(token), label=label)
    session.add(pairing)
    record_event(session, EntityType.COPILOT_PAIRING, pairing.id, "created", {"label": label})
    await session.flush()
    return pairing, token


def connection_code(settings: Settings, token: str) -> str:
    """Everything the extension needs to reach this Teky, as one string to paste."""
    parts = urlsplit(settings.public_url)
    code: dict[str, object] = {"v": 1, "url": f"{parts.scheme}://{parts.netloc}", "token": token}
    access_id = settings.access_client_id or None
    access_secret = secret_value(settings.access_client_secret)
    if access_id and access_secret:
        code |= {"access_id": access_id, "access_secret": access_secret}
    raw = json.dumps(code, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


async def revoke_pairing(session: AsyncSession, pairing: CopilotPairing) -> None:
    if pairing.revoked_at is not None:
        return
    pairing.revoked_at = datetime.now(UTC)
    record_event(session, EntityType.COPILOT_PAIRING, pairing.id, "revoked")
    await session.flush()


def valid_version(version: str | None) -> str | None:
    if version is None or len(version) > 32 or not _VERSION.fullmatch(version):
        return None
    return version


def latest_version(settings: Settings) -> str | None:
    """The extension version this Teky hands out, from the manifest the zip is built from."""
    try:
        manifest = json.loads(settings.copilot_manifest_path.read_text())
    except (OSError, ValueError):
        return None
    version = manifest.get("version") if isinstance(manifest, dict) else None
    return valid_version(version) if isinstance(version, str) else None


def download_url(settings: Settings) -> str:
    return f"{settings.web_origin}/teky-copilot.zip"


async def authenticate(
    session: AsyncSession, token: str, version: str | None = None
) -> CopilotPairing | None:
    pairing = await session.scalar(
        select(CopilotPairing).where(
            CopilotPairing.token_hash == hash_token(token), CopilotPairing.revoked_at.is_(None)
        )
    )
    if pairing is None:
        return None
    now = datetime.now(UTC)
    if pairing.last_used_at is None or now - pairing.last_used_at >= LAST_USED_EVERY:
        pairing.last_used_at = now
    version = valid_version(version)
    if version is not None and version != pairing.extension_version:
        pairing.extension_version = version
    return pairing


def _host(url: str) -> str:
    return (urlsplit(url).hostname or "").lower().rstrip(".")


def _on(host: str, domain: str) -> bool:
    return host == domain or host.endswith("." + domain)


def _linkedin(path: str, params: dict[str, list[str]]) -> str | None:
    if match := _LINKEDIN_VIEW.search(path):
        return match.group(1)
    # Search results and collections show the selected job beside the list.
    return next((v for v in params.get("currentJobId", []) if _DIGITS.match(v)), None)


def _handshake(path: str) -> str | None:
    match = _HANDSHAKE_JOB.search(path)
    return match.group(1) if match else None


def _indeed(params: dict[str, list[str]]) -> str | None:
    values = [v.lower() for name in ("jk", "vjk") for v in params.get(name, [])]
    return next((v for v in values if _INDEED_KEY.match(v)), None)


def listing_key(url: str) -> ListingKey | None:
    """The board and job id a listing or application page URL points at."""
    parts = urlsplit(url)
    host = _host(url)
    params = parse_qs(parts.query)
    found: tuple[JobSource, str | None]
    if _on(host, "linkedin.com"):
        found = JobSource.LINKEDIN, _linkedin(parts.path, params)
    elif _on(host, "joinhandshake.com"):
        found = JobSource.HANDSHAKE, _handshake(parts.path)
    # Indeed runs a site per country: indeed.com, ca.indeed.com, indeed.co.uk, ...
    elif "indeed" in host.split("."):
        found = JobSource.INDEED, _indeed(params)
    elif _on(host, "hiring.cafe"):
        hiring = hiringcafe.job_id(url)
        found = JobSource.HIRINGCAFE, hiring.lower() if hiring else None
    else:
        return None
    source, job_id = found
    return (source, job_id) if job_id else None


@dataclass(frozen=True, slots=True)
class Queued:
    app: Application
    approved_at: datetime
    pdf_path: str | None

    @property
    def job(self) -> Job:
        return self.app.job

    @property
    def platform(self) -> JobSource | None:
        platforms = self.job.platforms
        return next((p for p in platforms if p in BOARDS), platforms[0] if platforms else None)

    @property
    def listing_url(self) -> str:
        platform = self.platform
        url = next((s.url for s in self.job.sources if s.source is platform), None)
        return url or self.job.apply_url

    @property
    def keys(self) -> set[ListingKey]:
        return job_keys(self.job)


def job_keys(job: Job) -> set[ListingKey]:
    """The board listings a job is known by. Needs `sources` loaded."""
    keys = {(s.source, s.external_id.lower()) for s in job.sources if s.source in BOARDS}
    for url in [job.apply_url, *(s.url for s in job.sources)]:
        if (key := listing_key(url)) is not None:
            keys.add(key)
    return keys


def _ready(app: Application) -> bool:
    return app.channel is ApplicationChannel.COPILOT and app.status is ApplicationStatus.APPROVED


async def queued_applications(
    session: AsyncSession, application_id: uuid.UUID | None = None
) -> list[Queued]:
    """Approved copilot applications waiting for the user, oldest approval first."""
    approved_at = (
        select(func.max(ReviewItem.resolved_at))
        .where(ReviewItem.subject_id == Application.id, ReviewItem.status == ReviewStatus.APPROVED)
        .correlate(Application)
        .scalar_subquery()
    )
    stmt = (
        select(Application, approved_at, ResumeVersion.pdf_path)
        .outerjoin(ResumeVersion, ResumeVersion.id == Application.resume_version_id)
        .where(
            Application.channel == ApplicationChannel.COPILOT,
            Application.status == ApplicationStatus.APPROVED,
        )
        .options(
            selectinload(Application.job).selectinload(Job.company),
            selectinload(Application.job).selectinload(Job.sources),
        )
        .order_by(func.coalesce(approved_at, Application.updated_at), Application.id)
    )
    if application_id is not None:
        stmt = stmt.where(Application.id == application_id)
    rows = await session.execute(stmt)
    return [Queued(app, when or app.updated_at, pdf) for app, when, pdf in rows]


async def queued_application(session: AsyncSession, application_id: uuid.UUID) -> Queued:
    found = await queued_applications(session, application_id)
    if not found:
        raise NotQueued(f"application {application_id} isn't an approved copilot application")
    return found[0]


def _closeness(job: Job, title: str, company: str) -> float:
    title_score = fuzz.token_sort_ratio(normalize_text(title), normalize_text(job.title))
    company_score = fuzz.ratio(
        normalize_company_name(company), normalize_company_name(job.company.name)
    )
    return min(title_score, company_score) / 100


def match_listing(
    queued: Sequence[Queued], url: str, title: str | None, company: str | None
) -> tuple[Queued, float] | None:
    if (key := listing_key(url)) is not None:
        # A page with a job id that isn't queued is another posting, however alike it reads.
        return next(((item, 1.0) for item in queued if key in item.keys), None)
    return closest(queued, lambda item: item.job, title, company)


def closest[T](
    items: Sequence[T], job_of: Callable[[T], Job], title: str | None, company: str | None
) -> tuple[T, float] | None:
    if not title or not company or not items:
        return None
    score, best = max(
        ((_closeness(job_of(item), title, company), item) for item in items),
        key=lambda pair: pair[0],
    )
    if score < FUZZY_MIN:
        return None
    return best, round(min(score, FUZZY_MAX_CONFIDENCE), 2)


async def jobs_needing_description(session: AsyncSession) -> list[Job]:
    # The same jobs the dashboard lists as waiting, so a job its title ruled out isn't offered.
    return list(
        await session.scalars(
            select(Job)
            .where(waiting_for_description())
            .options(selectinload(Job.company), selectinload(Job.sources))
            .order_by(Job.fit_score.desc().nulls_last(), Job.created_at, Job.id)
        )
    )


async def match_job(
    session: AsyncSession, url: str, title: str | None, company: str | None
) -> tuple[Job, float] | None:
    jobs = await jobs_needing_description(session)
    if (key := listing_key(url)) is not None:
        return next(((job, 1.0) for job in jobs if key in job_keys(job)), None)
    return closest(jobs, lambda job: job, title, company)


@dataclass(frozen=True)
class OnFile:
    """The form as the user approved it on the dashboard."""

    fields: list[FormField]
    sheet: AnswerSheet


@dataclass(frozen=True)
class CopilotAnswers:
    sheet: AnswerSheet
    # Teky drafted answers for fields nobody has approved; they wait on the dashboard instead.
    needs_review: bool


async def form_on_file(session: AsyncSession, application_id: uuid.UUID) -> OnFile | None:
    form = await get_prepared(session, application_id)
    return OnFile(form_fields(form), form_sheet(form)) if form else None


def _unread(field: FormField) -> bool:
    # The extension falls back to the selector when it can't find a field's question.
    return not field.label.strip() or field.label == field.key


def _same_field(on_file: OnFile, field: FormField) -> FormField | None:
    """The approved field the page's one is, by its selector, or else by a question asked only
    once: a page that makes up its ids anew on each load still has the same questions. A field
    stored before its question could be read is new once the page shows the question."""
    for known in on_file.fields:
        if known.key == field.key:
            return None if _unread(known) and not _unread(field) else known
    alike = [
        known
        for known in on_file.fields
        if known.kind == field.kind
        and not _unread(known)
        and not _unread(field)
        and norm(known.label) == norm(field.label)
    ]
    return alike[0] if len(alike) == 1 else None


def _for_the_extension(sheet: AnswerSheet) -> AnswerSheet:
    """The extension picks a menu row by typing the answer, which hides every row that doesn't
    match, so it can't check a menu offers only what an answer must be among."""
    checked = [a for a in sheet.answers if a.only_among]
    if not checked:
        return sheet
    return AnswerSheet(
        answers=[a for a in sheet.answers if not a.only_among],
        unanswered=[
            *sheet.unanswered,
            *(
                Unanswered(
                    field_key=a.field_key,
                    reason=(
                        "this menu has to offer just one row to accept, which the extension "
                        "can't check: answer it here"
                        if a.sole_row
                        else f"this menu has to offer only {' and '.join(a.only_among)}, "
                        "which the extension can't check: answer it here"
                    ),
                )
                for a in checked
            ),
        ],
    )


def _approved_sheet(on_file: OnFile, fields: Sequence[FormField]) -> AnswerSheet:
    answers: list[Answer] = []
    unanswered: list[Unanswered] = []
    for field in fields:
        known = _same_field(on_file, field)
        if known is None:
            continue
        if (answer := on_file.sheet.answer_for(known.key)) is not None:
            answers.append(answer.model_copy(update={"field_key": field.key}))
        else:
            unanswered.append(Unanswered(field_key=field.key, reason="left blank on the dashboard"))
    return _for_the_extension(AnswerSheet(answers=answers, unanswered=unanswered))


async def answer_fields(
    session: AsyncSession,
    queued: Queued,
    fields: Sequence[FormField],
    *,
    settings: Settings,
    llm: LLM | None,
    pairing_id: uuid.UUID,
    on_file: OnFile | None,
    page_url: str | None = None,
) -> CopilotAnswers:
    """The approved answers when the dashboard has every field the page shows. Otherwise Teky
    drafts the rest and saves them to the application's form, which goes back to the user for
    approval before anything is filled. `on_file` is loaded before the model call, which runs
    outside any transaction."""
    fresh = [f for f in fields if on_file is None or _same_field(on_file, f) is None]
    if not fresh and on_file is not None:
        sheet = _approved_sheet(on_file, fields)
        _record_answers(session, queued.app.id, fields, sheet, pairing_id, review=False)
        return CopilotAnswers(sheet, needs_review=False)

    profile = load_profile(settings.profile_path)
    master = load_master(settings.resume_path) if settings.resume_path.is_file() else None
    travel_ok = travel_stance(settings.preferences_path)
    job = queued.job
    context = JobContext(
        title=job.title,
        company=job.company.name,
        description=job.description or "",
        location=every_office(job.location, ((s.source, s.raw) for s in job.sources)),
    )
    documents = Documents(
        resume=local_resume_pdf(settings.artifacts_dir, queued.pdf_path)
        if queued.pdf_path
        else None
    )

    async def answer(with_llm: LLM | None) -> AnswerSheet:
        return await map_answers(
            fresh,
            profile,
            master=master,
            documents=documents,
            job=context,
            llm=with_llm,
            model=settings.llm_model_smart,
            travel_ok=travel_ok,
        )

    try:
        drafted = await answer(llm)
    except LLMError:
        log.exception("copilot.llm_failed", application_id=str(queued.app.id))
        drafted = await answer(None)
    drafted = _for_the_extension(drafted)

    app = queued.app
    await session.refresh(app, with_for_update=True)
    if (
        app.status is not ApplicationStatus.APPROVED
        or app.channel is not ApplicationChannel.COPILOT
    ):
        raise NotQueued(f"application {app.id} changed while Teky drafted its answers")
    form = await get_prepared(session, app.id)
    if form is None:
        form = PreparedForm(application_id=app.id, blockers=[], fill_report=[])
        session.add(form)
        form.resume_version_id = app.resume_version_id
    kept = on_file or OnFile([], AnswerSheet(answers=[], unanswered=[]))
    redrafted = {f.key for f in fresh}
    form.adapter = "extension"
    form.form_url = page_url or form.form_url or job.apply_url
    form.fields = dump_items([*(f for f in kept.fields if f.key not in redrafted), *fresh])
    form.answers = dump_items(
        [*(a for a in kept.sheet.answers if a.field_key not in redrafted), *drafted.answers]
    )
    form.unanswered = dump_items(
        [*(u for u in kept.sheet.unanswered if u.field_key not in redrafted), *drafted.unanswered]
    )
    form.prepared_at = datetime.now(UTC)
    _record_answers(session, app.id, fields, drafted, pairing_id, review=True)
    await transition_application(
        session,
        app,
        ApplicationStatus.PENDING_REVIEW,
        reason="the extension read the form; approve Teky's answers before it fills them in",
    )
    return CopilotAnswers(AnswerSheet(answers=[], unanswered=[]), needs_review=True)


def _record_answers(
    session: AsyncSession,
    application_id: uuid.UUID,
    fields: Sequence[FormField],
    sheet: AnswerSheet,
    pairing_id: uuid.UUID,
    *,
    review: bool,
) -> None:
    record_event(
        session,
        EntityType.APPLICATION,
        application_id,
        "copilot_answers",
        {
            "fields": len(fields),
            "answered": len(sheet.answers),
            "unanswered": len(sheet.unanswered),
            "for_review": review,
            "pairing_id": str(pairing_id),
        },
    )


async def send_to_chrome(session: AsyncSession, app: Application) -> Application:
    """A stuck ATS application handed to the extension, for the user to finish in their own
    Chrome: for a site whose CAPTCHA keeps turning Teky's window away."""
    await session.refresh(app, with_for_update=True)
    stuck = app.status in WITH_A_PERSON and app.submitted_at is None
    if app.channel is not ApplicationChannel.ATS or not stuck:
        raise NotQueued(
            f"application {app.id} is a {app.status} {app.channel} one, not a stuck form"
        )
    app.channel = ApplicationChannel.COPILOT
    record_event(session, EntityType.APPLICATION, app.id, "sent_to_chrome", {})
    await transition_application(
        session,
        app,
        ApplicationStatus.APPROVED,
        reason="sent to the user's Chrome to finish with the extension",
        actor="human",
    )
    return app


async def in_chrome(session: AsyncSession, ids: Sequence[uuid.UUID]) -> set[uuid.UUID]:
    """The applications last sent to the user's Chrome and not taken back since."""
    if not ids:
        return set()
    rows = await session.execute(
        select(Event.entity_id, Event.kind)
        .where(
            Event.entity_type == EntityType.APPLICATION,
            Event.entity_id.in_(ids),
            Event.kind.in_(("sent_to_chrome", "taken_back_from_chrome")),
        )
        .order_by(Event.id)
    )
    latest = {entity_id: kind for entity_id, kind in rows}
    return {entity_id for entity_id, kind in latest.items() if kind == "sent_to_chrome"}


async def take_back_from_chrome(session: AsyncSession, app: Application) -> Application:
    """Undo send_to_chrome when the extension can't finish the form either, so Teky's own
    window can be tried again."""
    await session.refresh(app, with_for_update=True)
    waiting = (
        app.channel is ApplicationChannel.COPILOT
        and app.status is ApplicationStatus.APPROVED
        and app.submitted_at is None
        # Teky's own click into a CAPTCHA that held the form doesn't mean Chrome sent it.
        and (app.applied_at is None or await captcha_held(session, app))
    )
    if not waiting or app.id not in await in_chrome(session, [app.id]):
        raise NotQueued(
            f"application {app.id} is a {app.status} {app.channel} one, not a form sent to Chrome"
        )
    job = await session.get_one(Job, app.job_id)
    if fills_in_chrome_only(job.apply_url):
        raise NotQueued(f"application {app.id} can only be filled in Chrome")
    form = await get_prepared(session, app.id)
    if form is not None and form.adapter == "extension":
        # Its fields are the ones the extension read off the page, which Teky's window can't
        # fill in; without it the dashboard offers to prepare the form again.
        await session.delete(form)
    app.channel = ApplicationChannel.ATS
    record_event(session, EntityType.APPLICATION, app.id, "taken_back_from_chrome", {})
    was, reason = await _stuck_as(session, app.id)
    held = was is ApplicationStatus.CAPTCHA and await captcha_held(session, app)
    await transition_application(
        session,
        app,
        ApplicationStatus.CAPTCHA if held else ApplicationStatus.NEEDS_HUMAN,
        reason=reason or "taken back from Chrome to finish with Teky",
        actor="human",
        quiet=True,
    )
    return app


async def _stuck_as(
    session: AsyncSession, application_id: uuid.UUID
) -> tuple[ApplicationStatus | None, str | None]:
    """How and why the application was stuck when it was last sent to Chrome."""
    events = await session.scalars(
        select(Event)
        .where(
            Event.entity_type == EntityType.APPLICATION,
            Event.entity_id == application_id,
            Event.kind.in_(("status_changed", "sent_to_chrome")),
        )
        .order_by(Event.id)
    )
    stuck: tuple[ApplicationStatus | None, str | None] = (None, None)
    sent = stuck
    for event in events:
        if event.kind == "sent_to_chrome":
            sent = stuck
        elif (to := event.payload.get("to")) in WITH_A_PERSON:
            stuck = (ApplicationStatus(to), event.payload.get("reason"))
    return sent


async def confirm_submitted(
    session: AsyncSession, app: Application, *, pairing_id: uuid.UUID | None
) -> Application:
    """The user clicked submit themself; asking again changes nothing. Without a pairing, they
    said so on the dashboard instead of in the extension."""
    await session.refresh(app, with_for_update=True)
    if app.channel is ApplicationChannel.COPILOT and app.status is ApplicationStatus.SUBMITTED:
        return app
    if not _ready(app):
        raise NotQueued(f"application {app.id} is {app.status}, not an approved copilot one")
    app.applied_at = datetime.now(UTC)
    record_event(
        session,
        EntityType.APPLICATION,
        app.id,
        "copilot_submitted",
        {"pairing_id": str(pairing_id) if pairing_id else None},
    )
    reason = "submitted by the user through the copilot"
    await transition_application(
        session, app, ApplicationStatus.SUBMITTING, reason=reason, actor="human"
    )
    await transition_application(
        session, app, ApplicationStatus.SUBMITTED, reason=reason, actor="human"
    )
    return app


async def linkedin_drafts(
    session: AsyncSession, draft_id: uuid.UUID | None = None
) -> list[OutreachDraft]:
    stmt = (
        select(OutreachDraft)
        .where(
            OutreachDraft.channel == OutreachChannel.LINKEDIN,
            OutreachDraft.status == OutreachStatus.APPROVED,
        )
        .options(selectinload(OutreachDraft.contact).selectinload(Contact.company))
        .order_by(OutreachDraft.updated_at, OutreachDraft.id)
    )
    if draft_id is not None:
        stmt = stmt.where(OutreachDraft.id == draft_id)
    return list(await session.scalars(stmt))


async def linkedin_draft(session: AsyncSession, draft_id: uuid.UUID) -> OutreachDraft:
    found = await linkedin_drafts(session, draft_id)
    if not found:
        raise NotQueued(f"outreach draft {draft_id} isn't an approved LinkedIn draft")
    return found[0]


async def confirm_sent(
    session: AsyncSession, draft: OutreachDraft, *, pairing_id: uuid.UUID
) -> OutreachDraft:
    """The user clicked send themself; asking again changes nothing."""
    await session.refresh(draft, with_for_update=True)
    linkedin = draft.channel is OutreachChannel.LINKEDIN
    if linkedin and draft.status is OutreachStatus.SENT:
        return draft
    if not linkedin or draft.status is not OutreachStatus.APPROVED:
        raise NotQueued(
            f"outreach draft {draft.id} is {draft.status}, not an approved LinkedIn one"
        )
    record_event(
        session, EntityType.OUTREACH, draft.id, "copilot_sent", {"pairing_id": str(pairing_id)}
    )
    return await transition_outreach(
        session,
        draft,
        OutreachStatus.SENT,
        reason="sent by the user through the copilot",
        actor="human",
    )
