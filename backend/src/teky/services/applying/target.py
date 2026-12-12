import shutil
import uuid
from dataclasses import dataclass
from pathlib import Path

import structlog
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from teky.apply.browser import artifacts_for
from teky.apply.profile import ProfileError, load_profile
from teky.apply.sheet import (
    Documents,
    JobContext,
)
from teky.config import Settings
from teky.db.models import (
    Application,
    Company,
    Job,
    JobSourceRecord,
    ResumeVersion,
)
from teky.domain.applications import ApplicationStatus
from teky.domain.enums import EntityType, JobSource
from teky.domain.jobs import greenhouse_hosted_form
from teky.services.artifact_paths import local_resume_pdf
from teky.services.events import record_event
from teky.services.jobs import every_office
from teky.services.workflow import company_page

log = structlog.get_logger()


@dataclass(frozen=True, slots=True)
class _Target:
    url: str
    job: JobContext
    documents: Documents
    status: ApplicationStatus
    resume_version_id: uuid.UUID | None
    live: bool = False
    ats_job_id: str | None = None
    feed_links: frozenset[str] = frozenset()
    # Greenhouse's own form for this job, tried only if the company page won't load.
    hosted_form: str | None = None


async def _target(session: AsyncSession, app: Application, settings: Settings) -> _Target:
    job = await session.get_one(Job, app.job_id)
    company = await session.get_one(Company, job.company_id)
    resume = None
    if app.resume_version_id is not None:
        version = await session.get_one(ResumeVersion, app.resume_version_id)
        if version.pdf_path:
            resume = _named_resume(
                local_resume_pdf(settings.artifacts_dir, version.pdf_path), app.id, settings
            )
    sources = (
        await session.execute(
            select(JobSourceRecord.source, JobSourceRecord.url, JobSourceRecord.raw)
            .where(JobSourceRecord.job_id == job.id)
            .order_by(JobSourceRecord.seen_at.desc())
        )
    ).all()
    return _Target(
        url=job.apply_url,
        job=JobContext(
            title=job.title,
            company=company.name,
            description=job.description or "",
            location=every_office(job.location, ((source, raw) for source, _, raw in sources)),
            platforms=tuple(dict.fromkeys(source for source, _, _ in sources)),
        ),
        documents=Documents(
            resume=resume,
            # One letter per job, shared by every application for it; practice never drafts.
            drafts_dir=None if app.practice else settings.artifacts_dir / "jobs" / str(job.id),
            tectonic_bin=settings.tectonic_bin,
            tectonic_timeout=settings.tectonic_timeout,
        ),
        status=app.status,
        resume_version_id=app.resume_version_id,
        live=app.submit_live,
        ats_job_id=job.ats_job_id,
        feed_links=frozenset(url for source, url, _ in sources if source is JobSource.AGGREGATOR),
        hosted_form=(
            greenhouse_hosted_form(
                job.apply_url,
                job.ats_provider,
                job.ats_job_id,
                company.ats_provider,
                company.ats_slug,
            )
            if company_page(job.apply_url)
            else None
        ),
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


# A backstop: ingestion never starts an application for a job only an aggregator or a job
# list's off-ATS link leads to.
# One that gets here waits with the user, who can prepare it again once the job has the
# company's own link; nothing retries it by itself.
NO_COMPANY_LINK = "No company application link yet"
# SmartRecruiters answers Teky's browser with a DataDome CAPTCHA, so only his own Chrome fills it.
CHROME_ONLY = "Apply in your own Chrome with the extension"
# An employer's own site tends to refuse an outside application from one of its workers.
CURRENT_EMPLOYER = (
    "This is your current employer ({company}): apply through its internal careers site"
)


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
