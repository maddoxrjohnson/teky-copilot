import asyncio
import fcntl
import hashlib
import io
import os
import re
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Literal

import structlog
import yaml
from pydantic import BaseModel, ConfigDict, ValidationError
from pypdf import PasswordType, PdfReader
from pypdf.errors import PyPdfError

from teky.config import Settings
from teky.llm.base import LLM, LLMError, LLMNotConfigured, LLMUnavailable
from teky.llm.untrusted import UNTRUSTED_NOTE, untrusted
from teky.resume.models import (
    PROJECTS,
    Contact,
    Education,
    Experience,
    Fact,
    Link,
    MasterResume,
    Project,
    Schema,
)
from teky.resume.pdf import extract_text, reader_text
from teky.storage.yaml_files import SaveFailed, UnsavableText, write_bytes, write_yaml

log = structlog.get_logger()

MAX_UPLOAD_BYTES = 5 * 1024 * 1024
MAX_PAGES = 10
MIN_TEXT_CHARS = 50
# A resume is a few thousand characters; this only stops a huge PDF running up the bill.
MAX_TEXT_CHARS = 30_000
# Under the worker job's timeout, so a slow read still records that it failed.
IMPORT_DEADLINE = 540.0
IMPORT_JOB_TIMEOUT = 600
STUCK_AFTER = timedelta(minutes=30)

ORIGINAL_PDF = "original.pdf"
# Matches .gitignore's resume/*.local.*, so a draft holding personal details stays out of git.
IMPORT_STATE = "import.local.yaml"
IMPORT_LOCK = ".import.lock"


class UploadRefused(Exception):
    pass


class UploadTooLarge(UploadRefused):
    def __init__(self) -> None:
        super().__init__("That file is over 5 MB; upload a smaller PDF.")


class NotAPdf(UploadRefused):
    def __init__(self) -> None:
        super().__init__("That isn't a PDF Teky can open; upload an unlocked PDF.")


class PdfTooLong(UploadRefused):
    def __init__(self) -> None:
        super().__init__(f"That PDF is over {MAX_PAGES} pages; upload just your resume.")


class PdfHasNoText(UploadRefused):
    def __init__(self) -> None:
        super().__init__("This PDF has no text; export it from Word as a PDF and upload that.")


class ResumeImportFailed(Exception):
    pass


# What the model fills in. It has no ids: the model would invent clashing ones, so code adds them.


class ImportedLink(Schema):
    label: str
    url: str


class ImportedContact(Schema):
    name: str
    email: str | None
    phone: str | None
    location: str | None
    links: list[ImportedLink]


class ImportedEducation(Schema):
    school: str
    degree: str
    location: str | None
    start: str | None
    end: str | None
    gpa: str | None
    coursework: list[str]


class ImportedExperience(Schema):
    org: str
    role: str
    location: str | None
    start: str
    end: str
    bullets: list[str]


class ImportedProject(Schema):
    name: str
    tech: list[str]
    link: ImportedLink | None
    start: str | None
    end: str | None
    section: str
    bullets: list[str]


class ImportedSkills(Schema):
    category: str
    items: list[str]


class ImportedSection(Schema):
    title: str
    items: list[str]


class ImportedResume(Schema):
    contact: ImportedContact
    education: list[ImportedEducation]
    experience: list[ImportedExperience]
    projects: list[ImportedProject]
    skills: list[ImportedSkills]
    extras: list[ImportedSection]
    education_first: bool


class DraftSchema(BaseModel):
    model_config = ConfigDict(
        extra="forbid", frozen=True, json_schema_serialization_defaults_required=True
    )


class DraftLegalName(DraftSchema):
    first: str | None = None
    middle: str | None = None
    last: str | None = None


class DraftAddress(DraftSchema):
    street: str | None = None
    city: str | None = None
    state: str | None = None
    zip: str | None = None
    country: str | None = None


class DraftLinks(DraftSchema):
    linkedin: str | None = None
    github: str | None = None
    portfolio: str | None = None


class DraftEducation(DraftSchema):
    school: str | None = None
    degree: str | None = None
    major: str | None = None
    gpa: str | None = None
    start: date | None = None
    graduation: date | None = None


class ProfileDraft(DraftSchema):
    """The parts of a Profile a resume can tell, under the same names, all to be confirmed."""

    legal_name: DraftLegalName = DraftLegalName()
    preferred_name: str | None = None
    email: str | None = None
    phone: str | None = None
    address: DraftAddress = DraftAddress()
    links: DraftLinks = DraftLinks()
    education: DraftEducation = DraftEducation()


RESUME_SYSTEM = f"""\
You copy a resume, given as text pulled from its PDF, into structured data. Copy, don't write: \
keep every bullet's wording, every number and every name exactly as the resume has them, and \
add nothing the resume doesn't say.

- contact: the person's name, email, phone, location and links (LinkedIn, GitHub, a site), \
each link with a short label. Null for anything the resume doesn't show.
- education: each school, newest first, with the degree as written, dates as written (end is \
the graduation or expected graduation), GPA if shown, and coursework as a list of course names.
- experience: each job, newest first, with its organization, role, location, start and end as \
written ("Present" for a current job) and its bullet points, one string each. A role with no \
bullet points still goes in, with an empty list.
- projects: each project with its name, technologies, link, dates if shown, the heading it sits \
under on the resume (usually "Projects") and its bullet points.
- skills: each skills category as written, with its items.
- extras: any other section (certifications, leadership, awards, activities), titled as on the \
resume, each item one string.
- education_first: true when the resume leads with education, as a student's does; false for \
someone a few years into a career.

The PDF text may run lines together or break them mid-sentence; put each bullet back together.

{UNTRUSTED_NOTE}"""

PROFILE_SYSTEM = f"""\
You read a resume, given as text pulled from its PDF, and pick out the person's details for a \
job application profile. Copy only what the resume states and leave everything else null; \
never guess.

- legal_name: first, middle and last name as the resume shows them. preferred_name only when \
the resume gives a nickname, such as "Robert (Bob) Smith".
- email, phone: as written.
- address: street, city, state, zip and country, only the parts the resume shows.
- links: full LinkedIn, GitHub and personal site or portfolio URLs.
- education: the most recent school, with its degree (such as "B.S." or "Bachelor of \
Science"), major, GPA as written, and start and graduation dates as YYYY-MM-DD, using the first \
of the month when only a month and year are given.

{UNTRUSTED_NOTE}"""


@dataclass(frozen=True, slots=True)
class ImportedDraft:
    master: MasterResume
    # None when the model's answer for it was unusable; the user fills the profile in himself.
    profile: ProfileDraft | None
    warnings: list[str]


async def import_resume(llm: LLM, text: str, *, model: str) -> ImportedDraft:
    warnings: list[str] = []
    if len(text) > MAX_TEXT_CHARS:
        text = text[:MAX_TEXT_CHARS]
        warnings.append("Only the first part of a very long resume was read; check the end.")
    message = untrusted(text, source="resume")

    async def ask[T: BaseModel](system: str, schema: type[T]) -> T:
        return await llm.structured(
            system=system,
            messages=[{"role": "user", "content": message}],
            schema=schema,
            model=model,
        )

    async def profile_or_none() -> ProfileDraft | None:
        try:
            return await ask(PROFILE_SYSTEM, ProfileDraft)
        except LLMError as exc:
            log.warning("resume.import_profile_failed", error=str(exc)[:500])
            return None

    # A TaskGroup, so a failed resume call stops the profile call rather than leaving it to run.
    try:
        async with asyncio.TaskGroup() as group:
            resume_call = group.create_task(ask(RESUME_SYSTEM, ImportedResume))
            profile_call = group.create_task(profile_or_none())
    except ExceptionGroup as failed:
        raise failed.exceptions[0] from None
    profile = profile_call.result()
    if profile is None:
        warnings.append("Teky couldn't pick out your contact details; fill them in yourself.")
    master, left_out = to_master(resume_call.result())
    return ImportedDraft(master=master, profile=profile, warnings=warnings + left_out)


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


class _Ids:
    def __init__(self) -> None:
        self.used: set[str] = set()

    def take(self, base: str) -> str:
        base = base or "item"
        candidate, n = base, 1
        while candidate in self.used:
            n += 1
            candidate = f"{base}-{n}"
        self.used.add(candidate)
        return candidate


def _texts(items: list[str]) -> list[str]:
    return [stripped for item in items if (stripped := item.strip())]


def _facts(ids: _Ids, prefix: str, items: list[str]) -> list[Fact]:
    return [Fact(id=ids.take(f"{prefix}-{n}"), text=t) for n, t in enumerate(_texts(items), 1)]


def _link(link: ImportedLink | None) -> Link | None:
    return Link(label=link.label, url=link.url) if link and link.url.strip() else None


def to_master(resume: ImportedResume) -> tuple[MasterResume, list[str]]:
    entry_ids, fact_ids = _Ids(), _Ids()
    warnings: list[str] = []
    contact = resume.contact
    if not contact.email:
        warnings.append("No email address was found; add yours.")
    experience = []
    for job in resume.experience:
        if not _texts(job.bullets):
            warnings.append(f"Left out {job.role} at {job.org}: it has no bullet points.")
            continue
        entry_id = entry_ids.take(_slug(job.org))
        experience.append(
            Experience(
                id=entry_id,
                org=job.org,
                role=job.role,
                location=job.location,
                start=job.start,
                end=job.end or "Present",
                bullets=_facts(fact_ids, entry_id, job.bullets),
            )
        )
    projects = []
    for project in resume.projects:
        if not _texts(project.bullets):
            warnings.append(f"Left out the project {project.name}: it has no bullet points.")
            continue
        entry_id = entry_ids.take(_slug(project.name))
        projects.append(
            Project(
                id=entry_id,
                name=project.name,
                tech=_texts(project.tech),
                link=_link(project.link),
                start=project.start,
                end=project.end,
                section=project.section.strip() or PROJECTS,
                bullets=_facts(fact_ids, entry_id, project.bullets),
            )
        )
    skills: dict[str, list[str]] = {}
    for group in resume.skills:
        if (items := _texts(group.items)) and (category := group.category.strip()):
            skills.setdefault(category, []).extend(items)
    extras: dict[str, list[Fact]] = {}
    for section in resume.extras:
        if (title := section.title.strip()) and _texts(section.items):
            extras.setdefault(title, []).extend(_facts(fact_ids, _slug(title), section.items))
    try:
        master = MasterResume(
            contact=Contact(
                name=contact.name,
                email=contact.email or "",
                phone=contact.phone,
                location=contact.location,
                links=[link for raw in contact.links if (link := _link(raw))],
            ),
            education=[
                Education(
                    school=school.school,
                    degree=school.degree,
                    location=school.location,
                    start=school.start,
                    end=school.end or "",
                    gpa=school.gpa,
                    coursework=_facts(
                        fact_ids, f"{_slug(school.school)}-course", school.coursework
                    ),
                )
                for school in resume.education
            ],
            experience=experience,
            projects=projects,
            skills=skills,
            extras=extras,
            education_first=resume.education_first,
        )
    except ValidationError as exc:
        raise ResumeImportFailed(f"the imported resume isn't valid: {exc}") from exc
    return master, warnings


# Upload and import state, kept beside the master resume.

ImportStatus = Literal["reading", "ready", "failed"]


class ImportState(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    status: ImportStatus
    sha256: str
    uploaded_at: datetime
    error: str | None = None
    master: MasterResume | None = None
    profile: ProfileDraft | None = None
    warnings: list[str] = []
    # Set once he saves the master after this read, so a later visit doesn't review it again.
    confirmed: bool = False


def original_pdf(settings: Settings) -> Path:
    return settings.resume_path.parent / ORIGINAL_PDF


def import_state_path(settings: Settings) -> Path:
    return settings.resume_path.parent / IMPORT_STATE


def read_import_state(settings: Settings) -> ImportState | None:
    try:
        text = import_state_path(settings).read_text(encoding="utf-8")
        return ImportState.model_validate(yaml.safe_load(text))
    except (OSError, UnicodeDecodeError, yaml.YAMLError, ValidationError):
        return None


def check_pdf(data: bytes) -> None:
    """Refuse a file Teky can't read a resume from. Slow, so call it off the event loop."""
    if len(data) > MAX_UPLOAD_BYTES:
        raise UploadTooLarge()
    if not data.startswith(b"%PDF-"):
        raise NotAPdf()
    try:
        reader = PdfReader(io.BytesIO(data))
        locked = reader.is_encrypted and reader.decrypt("") == PasswordType.NOT_DECRYPTED
        pages = 0 if locked else len(reader.pages)
        text = "" if locked or pages > MAX_PAGES else reader_text(reader)
    except Exception as exc:
        # A broken file can make pypdf raise almost anything; it's still the file's fault.
        raise NotAPdf() from exc
    if locked:
        raise NotAPdf()
    if pages > MAX_PAGES:
        raise PdfTooLong()
    if sum(not char.isspace() for char in text) < MIN_TEXT_CHARS:
        raise PdfHasNoText()


@contextmanager
def import_lock(settings: Settings) -> Iterator[None]:
    # A file lock, since uploads (the API) and reads (the worker) run in separate processes.
    settings.resume_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(settings.resume_path.parent / IMPORT_LOCK, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def store_upload(settings: Settings, data: bytes, now: datetime) -> ImportState:
    check_pdf(data)
    state = ImportState(status="reading", sha256=hashlib.sha256(data).hexdigest(), uploaded_at=now)
    with import_lock(settings):
        write_bytes(original_pdf(settings), data)
        write_yaml(import_state_path(settings), state)
    return state


def confirm_import(settings: Settings, uploaded_at: datetime) -> None:
    """Mark the finished read of the upload made at `uploaded_at` as reviewed, once the master is
    saved from it. A newer upload stays unconfirmed. Blocking."""
    with import_lock(settings):
        state = read_import_state(settings)
        if state is None or state.status != "ready" or state.confirmed:
            return
        if state.uploaded_at != uploaded_at:
            return
        write_yaml(import_state_path(settings), state.model_copy(update={"confirmed": True}))


UNREACHABLE = "Teky couldn't reach the AI model to read your resume. Upload it again in a while."
UNREADABLE = (
    "Teky couldn't read your resume. Upload it again, or try a PDF exported straight from Word."
)
NOT_SET_UP = (
    "Teky has no working AI model key, so it can't read resumes yet. Ask whoever runs Teky to "
    "add one, then upload again."
)
TOO_SLOW = "Reading your resume took too long. Upload it again."
GONE = "Teky lost the uploaded file. Upload it again."
UNQUEUED = "Teky couldn't start reading your resume. Upload it again in a while."


def finish_import(
    settings: Settings, sha256: str, update: dict[str, object]
) -> ImportStatus | None:
    """Write the outcome for this upload, unless a newer one replaced it. Blocking."""
    path = import_state_path(settings)
    with import_lock(settings):
        state = read_import_state(settings)
        if state is None or state.sha256 != sha256:
            return None
        status: ImportStatus = "ready" if "error" not in update else "failed"
        try:
            write_yaml(path, state.model_copy(update={**update, "status": status}))
        except (UnsavableText, SaveFailed) as exc:
            log.error("resume.import_unsaved", error=str(exc))
            status = "failed"
            try:
                write_yaml(path, state.model_copy(update={"status": status, "error": UNREADABLE}))
            except SaveFailed:
                return None
        return status


async def read_upload(llm: LLM, settings: Settings, sha256: str) -> ImportStatus | None:
    """Read the uploaded PDF into a draft. None, writing nothing, when a newer upload replaced
    it while this one waited or ran."""
    state = await asyncio.to_thread(read_import_state, settings)
    if state is None or state.sha256 != sha256:
        return None
    try:
        async with asyncio.timeout(IMPORT_DEADLINE):
            update = await _read(llm, settings, sha256)
    except TimeoutError:
        update = {"error": TOO_SLOW}
    return await asyncio.to_thread(finish_import, settings, sha256, update)


async def _read(llm: LLM, settings: Settings, sha256: str) -> dict[str, object]:
    try:
        data = await asyncio.to_thread(original_pdf(settings).read_bytes)
    except OSError:
        return {"error": GONE}
    if hashlib.sha256(data).hexdigest() != sha256:
        # Only while a newer upload is half written; finish_import then finds its state.
        return {"error": GONE}
    try:
        text = await asyncio.to_thread(extract_text, io.BytesIO(data))
        draft = await import_resume(llm, text, model=settings.llm_model_smart)
    except LLMNotConfigured as exc:
        log.error("resume.import_not_configured", error=str(exc))
        return {"error": NOT_SET_UP}
    except LLMUnavailable as exc:
        log.warning("resume.import_unavailable", error=str(exc))
        return {"error": UNREACHABLE}
    except (LLMError, ResumeImportFailed, PyPdfError, ValueError) as exc:
        log.warning("resume.import_failed", error=str(exc)[:500])
        return {"error": UNREADABLE}
    return {"master": draft.master, "profile": draft.profile, "warnings": draft.warnings}


def shown_state(state: ImportState | None, now: datetime) -> ImportState | None:
    # A worker that died or never ran leaves no outcome; past this, none is coming.
    if state is not None and state.status == "reading" and now - state.uploaded_at > STUCK_AFTER:
        return state.model_copy(update={"status": "failed", "error": TOO_SLOW})
    return state
