import re
import uuid
from typing import Any

from sqlalchemy import ColumnElement, and_, exists, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from teky.ats.clients import UNSUPPORTED
from teky.db.models import Application, Company, Event, Job, holds_job, in_flight
from teky.domain.applications import ApplicationStatus
from teky.domain.enums import ApplicationChannel, DescriptionSource, EntityType
from teky.domain.jobs import DESCRIPTION_MAX_CHARS, DESCRIPTION_MIN_CHARS, usable_description
from teky.services.events import record_event
from teky.services.workflow import transition_application

# What tailoring said before it learned to send these jobs back instead.
LEGACY_NO_DESCRIPTION = "the job has no description to tailor against"

_BLANK_LINES = re.compile(r"\n{3,}")
_SPACES = re.compile(r"[ \t\f\v]+")


class DescriptionRefused(Exception):
    pass


class DescriptionTooShort(Exception):
    def __init__(self) -> None:
        super().__init__(f"a description needs at least {DESCRIPTION_MIN_CHARS} characters")


class NeedsDescription(Exception):
    def __init__(self, job: Job) -> None:
        super().__init__(f"job {job.id} has no description yet; add one first")
        self.job = job


def described() -> ColumnElement[bool]:
    # Trimmed the way usable_description trims, newlines and tabs too, or a padded short text
    # would count as described here and be rescored on every pass.
    trimmed = func.regexp_replace(Job.description, r"^\s+|\s+$", "", "g")
    long_enough = func.coalesce(func.length(trimmed), 0) >= DESCRIPTION_MIN_CHARS
    # is_distinct_from, because the source is NULL while a job has no description at all.
    return and_(long_enough, Job.description_source.is_distinct_from(DescriptionSource.SNIPPET))


def unapplied() -> ColumnElement[bool]:
    return ~exists().where(Application.job_id == Job.id, holds_job())


def waiting_for_description() -> ColumnElement[bool]:
    return and_(
        Job.closed_at.is_(None),
        Job.fit_score.is_not(None),
        Job.fit_provisional.is_(True),
        ~described(),
        unapplied(),
    )


def clean_description(text: str) -> str:
    lines = (_SPACES.sub(" ", line).strip() for line in text.replace("\r\n", "\n").split("\n"))
    return _BLANK_LINES.sub("\n\n", "\n".join(lines)).strip()[:DESCRIPTION_MAX_CHARS]


async def set_description(
    session: AsyncSession,
    job: Job,
    text: str,
    source: DescriptionSource,
    *,
    extra: dict[str, Any] | None = None,
    only_if_missing: bool = False,
) -> Job:
    # The text comes from a stranger's web page, so it only ever reaches a model inside an
    # untrusted block, like any other posting.
    await session.refresh(job, with_for_update=True)
    if job.closed_at is not None:
        raise DescriptionRefused(f"job {job.id} is closed")
    # Checked under the lock: a send racing another, or an ATS link, may have filled it.
    if only_if_missing and job.has_description:
        raise DescriptionRefused(f"job {job.id} already has a description")
    if job.description_source is DescriptionSource.ATS:
        raise DescriptionRefused(f"job {job.id} has the description its ATS listing gives")
    # A finished application keeps no claim on the text: applying again needs the new one.
    active = await session.scalar(
        select(Application.id).where(Application.job_id == job.id, in_flight())
    )
    if active is not None:
        raise DescriptionRefused(
            f"job {job.id} already has application {active}, tailored against what it had"
        )
    cleaned = clean_description(text)
    if not usable_description(cleaned):
        raise DescriptionTooShort
    previous = job.description_source
    job.description = cleaned
    job.description_source = source
    # A score given without this text can't stand; the next pass rescores it. A job its
    # preferences ruled out stays out: the rescore would only check the alert's title again.
    if job.fit_score is not None and not await _rejected(session, job):
        job.fit_provisional = True
    record_event(
        session,
        EntityType.JOB,
        job.id,
        "description_added",
        {"source": source, "chars": len(cleaned), "replaced": previous} | (extra or {}),
    )
    await session.flush()
    return job


async def _rejected(session: AsyncSession, job: Job) -> bool:
    rejection = await session.scalar(
        select(Event.payload["rejected"])
        .where(
            Event.entity_type == EntityType.JOB,
            Event.entity_id == job.id,
            Event.kind == "fit_scored",
        )
        .order_by(Event.id.desc())
        .limit(1)
    )
    return rejection is not None


async def shelve(
    session: AsyncSession, app: Application, job: Job, reason: str, *, actor: str
) -> None:
    await transition_application(
        session, app, ApplicationStatus.WITHDRAWN, reason=reason, actor=actor
    )
    if job.fit_score is not None and not job.has_description:
        job.fit_provisional = True
    record_event(
        session,
        EntityType.JOB,
        job.id,
        "needs_description",
        {"application_id": str(app.id), "reason": reason, "actor": actor},
    )
    await session.flush()


async def repair_platform_applications(session: AsyncSession) -> list[uuid.UUID]:
    rows = await session.execute(
        select(Application, Job)
        .join(Job, Application.job_id == Job.id)
        .where(
            Application.status == ApplicationStatus.NEEDS_HUMAN,
            Application.channel == ApplicationChannel.COPILOT,
            Application.failure_reason == LEGACY_NO_DESCRIPTION,
            Application.resume_version_id.is_(None),
            Application.applied_at.is_(None),
            Application.submitted_at.is_(None),
        )
        .order_by(Application.created_at, Application.id)
        .with_for_update(of=Application)
    )
    shelved = []
    for app, job in rows:
        await shelve(session, app, job, "withdrawn: the job had no description", actor="repair")
        shelved.append(app.id)
    return shelved


async def recheck_waiting(session: AsyncSession) -> tuple[int, int]:
    """Send every job still waiting for a description back through the next ingest: its company's
    ATS lookup runs again (discovery may have learned new tricks since), then it's rescored. Jobs
    and companies, how many of each."""
    job_ids = list(await session.scalars(select(Job.id).where(waiting_for_description())))
    if not job_ids:
        return 0, 0
    company_ids = select(Job.company_id).where(Job.id.in_(job_ids))
    # A board already known for the company is re-read on every pass anyway.
    unknown = or_(Company.ats_provider.is_(None), Company.ats_provider.in_(UNSUPPORTED))
    companies = await session.execute(
        update(Company)
        .where(Company.id.in_(company_ids), unknown)
        .values(ats_checked_at=None)
        .returning(Company.id)
    )
    await session.execute(update(Job).where(Job.id.in_(job_ids)).values(fit_score=None))
    return len(job_ids), len(companies.all())


async def rescore_open(session: AsyncSession) -> int:
    """Score every open job not applied to again on the next ingest, as after a change to the
    profile or preferences the scorer reads. How many."""
    job_ids = list(
        await session.scalars(
            select(Job.id).where(Job.closed_at.is_(None), Job.fit_score.is_not(None), unapplied())
        )
    )
    if job_ids:
        await session.execute(update(Job).where(Job.id.in_(job_ids)).values(fit_score=None))
    return len(job_ids)
