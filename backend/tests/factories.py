import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from teky.db.models import (
    Application,
    Company,
    Contact,
    Event,
    Job,
    OutreachDraft,
    ResumeVersion,
    ReviewItem,
)
from teky.domain.applications import ApplicationStatus
from teky.domain.enums import ApplicationChannel, JobSource, OutreachChannel, ReviewStatus
from teky.domain.jobs import JobPosting
from teky.domain.outreach import OutreachStatus
from teky.services.jobs import upsert_company, upsert_job_from_source

# Long enough to score and tailor against, which an alert's teaser line never is.
DESCRIPTION = (
    "You will build and run the backend services behind our product, in Python on PostgreSQL. "
    "We care about tests, observability and small, frequent releases, and we pair a lot. New "
    "grads welcome: you need some SQL, a little Docker and the will to learn the rest."
)


def posting(**overrides: Any) -> JobPosting:
    fields: dict[str, Any] = {
        "company_name": "Acme, Inc.",
        "title": "Backend Engineer",
        "location": "Remote",
        "apply_url": "https://boards.greenhouse.io/acme/jobs/1",
        "source": JobSource.GREENHOUSE,
        "external_id": "1",
        "url": "https://boards.greenhouse.io/acme/jobs/1",
    }
    return JobPosting(**(fields | overrides))


async def make_job(
    db: AsyncSession,
    title: str = "Backend Engineer",
    *,
    company: str = "Acme",
    fit_score: float | None = None,
    posted_at: datetime | None = None,
    closed: bool = False,
    description: str | None = None,
) -> Job:
    unique = str(uuid.uuid4())
    job = await upsert_job_from_source(
        db,
        posting(
            company_name=company,
            title=title,
            location=f"Remote {unique}",
            apply_url=f"https://boards.greenhouse.io/acme/jobs/{unique}",
            external_id=unique,
            posted_at=posted_at,
            description=description,
        ),
    )
    job.fit_score = fit_score
    if closed:
        job.closed_at = datetime.now(UTC)
    await db.flush()
    return job


async def make_application(
    db: AsyncSession,
    job: Job | None = None,
    status: ApplicationStatus = ApplicationStatus.DISCOVERED,
    *,
    resume: bool | None = None,
    channel: ApplicationChannel = ApplicationChannel.ATS,
    practice: bool = False,
) -> Application:
    """By default an application past matched gets a resume, as tailoring would have made one."""
    job = job or await make_job(db)
    app = Application(job_id=job.id, status=status, channel=channel, practice=practice)
    if resume is None:
        resume = status not in (ApplicationStatus.DISCOVERED, ApplicationStatus.MATCHED)
    if resume:
        version = ResumeVersion(job_id=job.id, tex_source="\\documentclass{article}")
        db.add(version)
        await db.flush()
        app.resume_version_id = version.id
    db.add(app)
    await db.flush()
    return app


async def make_draft(
    db: AsyncSession,
    company: Company | None = None,
    status: OutreachStatus = OutreachStatus.DRAFT,
) -> OutreachDraft:
    company = company or await upsert_company(db, "Acme")
    # One person per name at a company, so later drafts to that company go to the same Ada.
    contact = await db.scalar(
        select(Contact).where(Contact.company_id == company.id, Contact.normalized_name == "ada")
    )
    if contact is None:
        contact = Contact(company_id=company.id, full_name="Ada", source="manual", confidence=0.9)
        db.add(contact)
        await db.flush()
    draft = OutreachDraft(
        contact_id=contact.id, channel=OutreachChannel.EMAIL, status=status, body="hi"
    )
    db.add(draft)
    await db.flush()
    return draft


async def events_for(db: AsyncSession, entity_id: uuid.UUID) -> list[Event]:
    rows = await db.scalars(select(Event).where(Event.entity_id == entity_id).order_by(Event.id))
    return list(rows)


async def reviews_for(
    db: AsyncSession, subject_id: uuid.UUID, status: ReviewStatus | None = None
) -> list[ReviewItem]:
    query = select(ReviewItem).where(ReviewItem.subject_id == subject_id)
    if status is not None:
        query = query.where(ReviewItem.status == status)
    rows = await db.scalars(query)
    return list(rows)
