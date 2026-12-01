from collections.abc import Collection, Iterable
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from teky.ats.discovery import on_ats_host
from teky.db.models import Company, Job, JobSourceRecord
from teky.domain.enums import AtsProvider, DescriptionSource, EntityType, JobSource
from teky.domain.jobs import (
    JobPosting,
    aggregator_link,
    names_listing,
    normalize_company_name,
    normalize_text,
    same_url,
    usable_description,
)
from teky.ingest.message import GMAIL_HOST
from teky.services.events import record_event


def no_company_link(url: str | None, listed: Collection[str]) -> bool:
    """Whether the link is one Teky never opens: an aggregator's redirect, or a job list's link
    that isn't on an ATS. `listed` holds the links the job's lists gave (see `feed_links`)."""
    if aggregator_link(url):
        return True
    return url in listed and not on_ats_host(url)


def _gmail_link(url: str | None) -> bool:
    return urlsplit(url or "").hostname == GMAIL_HOST


def _replaceable_apply_link(url: str | None, listed: Collection[str]) -> bool:
    """A link the ATS listing should replace: one Teky never opens, or the Gmail message link an
    email-only job falls back to."""
    return _gmail_link(url) or no_company_link(url, listed)


def feed_links(sources: Iterable[JobSourceRecord]) -> set[str]:
    return {s.url for s in sources if s.source is JobSource.AGGREGATOR}


def every_office(
    location: str | None, sources: Iterable[tuple[JobSource, dict[str, Any]]]
) -> str | None:
    """Job.location holds one place, maybe an alert's; an Ashby or Lever listing that names
    more offices adds them, so a rule comparing towns sees there's more than one."""
    offices = [location]
    for source, raw in sources:
        if source is JobSource.ASHBY:
            primary = raw.get("location")
            secondary = raw.get("secondaryLocations")
            listed = [
                o.get("location")
                for o in (secondary if isinstance(secondary, list) else [])
                if isinstance(o, dict)
            ]
        elif source is JobSource.LEVER:
            categories = raw.get("categories")
            categories = categories if isinstance(categories, dict) else {}
            primary = categories.get("location")
            all_locations = categories.get("allLocations")
            listed = all_locations if isinstance(all_locations, list) else []
        else:
            continue
        offices += [primary, *listed]
    named = dict.fromkeys(o.strip() for o in offices if isinstance(o, str) and o.strip())
    return "; ".join(named) or None


def lacks_company_link(url: str | None, listed: Collection[str], ats_job_id: str | None) -> bool:
    """Only a link Teky never opens leads to the job, so there's no form to fill until ATS
    linking or a board poll finds the company's own listing."""
    return ats_job_id is None and no_company_link(url, listed)


async def upsert_company(
    session: AsyncSession,
    name: str,
    *,
    domain: str | None = None,
    ats_provider: AtsProvider | None = None,
    ats_slug: str | None = None,
    careers_url: str | None = None,
) -> Company:
    normalized = normalize_company_name(name)
    known: dict[str, Any] = {
        "domain": domain,
        "ats_provider": ats_provider,
        "ats_slug": ats_slug,
        "careers_url": careers_url,
    }
    company = await _company_named(session, normalized)
    if company is None:
        created: Company | None = await session.scalar(
            insert(Company)
            .values(name=name, normalized_name=normalized, **known)
            .on_conflict_do_nothing(index_elements=[Company.normalized_name])
            .returning(Company)
        )
        if created is not None:
            return created
        company = await _company_named(session, normalized)
        assert company is not None

    # Later sightings only fill gaps; they never overwrite what is already known. Rows with
    # nothing to fill are left unlocked so concurrent ingests don't queue up on them.
    gaps = {
        col: func.coalesce(getattr(Company, col), value)
        for col, value in known.items()
        if value is not None and getattr(company, col) is None
    }
    if not gaps:
        return company
    filled = update(Company).where(Company.id == company.id).values(gaps).returning(Company)
    return (await session.scalars(filled, execution_options={"populate_existing": True})).one()


async def upsert_job_from_source(session: AsyncSession, posting: JobPosting) -> Job:
    company = await upsert_company(session, posting.company_name, ats_provider=posting.ats_provider)
    job = await _find_listing(session, posting)
    repost_of = None
    if job is None:
        job = await _find_resighted(session, posting)
        if job is not None and _reposted(job, posting):
            repost_of, job = job, None
            await _retire(session, repost_of)
    if job is None:
        job = await _insert_job(session, company, posting, repost_of=repost_of)
    else:
        # A teaser from one alert gives way to the full text another source carries. A job left
        # provisional is rescored once it has it; any other score is a final rejection.
        better = job.description is None or usable_description(posting.description)
        if posting.description and better and not job.has_description:
            job.description = posting.description
            job.description_source = _source_of(posting)
        job.posted_at = job.posted_at or posting.posted_at
        job.location = job.location or posting.location
        if job.ats_job_id is None and posting.ats_job_id is not None:
            job.ats_provider = posting.ats_provider
            job.ats_job_id = posting.ats_job_id
            # An aggregator's link is only a redirect Teky won't follow, and an email's link is
            # Gmail itself; the ATS listing is the one to apply through.
            if _replaceable_apply_link(job.apply_url, await _feed_links(session, job)):
                job.apply_url = posting.apply_url

    seen = insert(JobSourceRecord).values(
        job_id=job.id,
        source=posting.source,
        external_id=posting.external_id,
        url=posting.url,
        raw=posting.raw,
    )
    # job_id is re-pointed too: an ATS id learned later can resolve the listing to another job.
    refreshed = {
        "job_id": seen.excluded.job_id,
        "url": seen.excluded.url,
        "raw": seen.excluded.raw,
        "seen_at": func.now(),
        "updated_at": func.now(),
    }
    await session.execute(
        seen.on_conflict_do_update(
            index_elements=[JobSourceRecord.source, JobSourceRecord.external_id], set_=refreshed
        )
    )
    return job


def _source_of(posting: JobPosting) -> DescriptionSource:
    if posting.ats_job_id:
        return DescriptionSource.ATS
    # Adzuna's API cuts every description to a teaser; other sources send what they have.
    return (
        DescriptionSource.SNIPPET if posting.source is JobSource.ADZUNA else DescriptionSource.ALERT
    )


async def _company_named(session: AsyncSession, normalized: str) -> Company | None:
    return await session.scalar(select(Company).where(Company.normalized_name == normalized))


def _reposted(job: Job, posting: JobPosting) -> bool:
    # The same company, title and location again, but not the same listing: the role was posted
    # anew (a new season, say), and an application to the old one mustn't stand in for it.
    if job.closed_at is not None:
        return True
    if job.ats_job_id is None or posting.ats_job_id is None:
        return False
    return (job.ats_provider, job.ats_job_id) != (posting.ats_provider, posting.ats_job_id)


async def _retire(session: AsyncSession, job: Job) -> None:
    # Hands the dedupe key on to the new posting; the old one keeps its role key.
    job.dedupe_key = f"{job.dedupe_key[:55]}~{job.id.hex[:8]}"
    await session.flush()


async def find_job(session: AsyncSession, posting: JobPosting) -> Job | None:
    return await _find_listing(session, posting) or await _find_resighted(session, posting)


async def _find_resighted(session: AsyncSession, posting: JobPosting) -> Job | None:
    # A job carried over from older data can hold a stale location, so its dedupe key misses
    # while its apply URL still names the listing.
    return await _find_by_apply_url(session, posting) or await session.scalar(
        select(Job).where(Job.dedupe_key == posting.dedupe_key)
    )


async def _find_by_apply_url(session: AsyncSession, posting: JobPosting) -> Job | None:
    parts = urlsplit(posting.apply_url or "")
    path = parts.path.rstrip("/")
    # A link to the email a job came in (no link of its own) is told apart only by its
    # fragment, which same_url ignores.
    if not path or parts.fragment or parts.hostname == GMAIL_HOST:
        return None
    if not names_listing(posting.apply_url):
        return None
    pattern = _escape_like(f"://{parts.netloc}{path}".lower())
    candidates = await session.scalars(
        select(Job)
        .join(Company)
        .where(
            Company.normalized_name == normalize_company_name(posting.company_name),
            func.lower(Job.apply_url).like(f"%{pattern}%", escape="\\"),
        )
    )
    # same_url lets a page without the job parameter match a link with one, so check both ways.
    matches = [
        job
        for job in candidates
        if same_url(posting.apply_url, job.apply_url) and same_url(job.apply_url, posting.apply_url)
    ]
    # A link naming a listing can still be shared by several jobs (a repost, say); then it
    # can't tell which one this is.
    if len(matches) != 1:
        return None
    [job] = matches
    if normalize_text(job.title) != normalize_text(posting.title):
        return None
    listed = (job.ats_provider, job.ats_job_id) != (posting.ats_provider, posting.ats_job_id)
    if job.ats_job_id and posting.ats_job_id and listed:
        return None
    return job


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


async def _feed_links(session: AsyncSession, job: Job) -> set[str]:
    return set(
        await session.scalars(
            select(JobSourceRecord.url).where(
                JobSourceRecord.job_id == job.id, JobSourceRecord.source == JobSource.AGGREGATOR
            )
        )
    )


async def _find_by_ats_id(session: AsyncSession, posting: JobPosting) -> Job | None:
    if not (posting.ats_provider and posting.ats_job_id):
        return None
    return await session.scalar(
        select(Job).where(
            Job.ats_provider == posting.ats_provider, Job.ats_job_id == posting.ats_job_id
        )
    )


async def _find_listing(session: AsyncSession, posting: JobPosting) -> Job | None:
    job = await _find_by_ats_id(session, posting)
    if job is not None:
        return job
    # A platform's own listing id outlives edits to the title or location it was keyed on.
    job = await session.scalar(
        select(Job)
        .join(JobSourceRecord)
        .where(
            JobSourceRecord.source == posting.source,
            JobSourceRecord.external_id == posting.external_id,
        )
    )
    return job


async def _insert_job(
    session: AsyncSession, company: Company, posting: JobPosting, *, repost_of: Job | None = None
) -> Job:
    # No conflict target: a concurrent ingest can win on dedupe_key or on the ATS id.
    stmt = (
        insert(Job)
        .values(
            company_id=company.id,
            title=posting.title,
            location=posting.location,
            workplace=posting.workplace,
            description=posting.description,
            description_source=_source_of(posting) if posting.description else None,
            apply_url=posting.apply_url,
            ats_provider=posting.ats_provider,
            ats_job_id=posting.ats_job_id,
            posted_at=posting.posted_at,
            dedupe_key=posting.dedupe_key,
            role_key=repost_of.role_key if repost_of else posting.dedupe_key,
        )
        .on_conflict_do_nothing()
        .returning(Job)
    )
    job = await session.scalar(stmt)
    if job is None:
        # Only the row holding a unique key the insert hit; an apply-URL match could be another.
        job = await _find_by_ats_id(session, posting) or await session.scalar(
            select(Job).where(Job.dedupe_key == posting.dedupe_key)
        )
        assert job is not None
        return job
    payload: dict[str, Any] = {"source": posting.source}
    if repost_of is not None:
        payload["repost_of"] = str(repost_of.id)
    record_event(session, EntityType.JOB, job.id, "discovered", payload)
    return job
