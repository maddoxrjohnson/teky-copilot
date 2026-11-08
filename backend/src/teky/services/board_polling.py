import hashlib
import json
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from time import monotonic

import httpx
import structlog
from sqlalchemy import exists, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from teky.ats.base import AtsJob
from teky.ats.clients import fetch_jobs, with_description
from teky.config import Settings
from teky.db.models import Application, Company, Event, Job
from teky.domain.applications import ApplicationStatus
from teky.domain.enums import AtsProvider, EntityType, JobSource
from teky.domain.jobs import JobPosting
from teky.http import RefusedHost
from teky.llm.base import LLM
from teky.preferences import Preferences
from teky.services.events import record_event
from teky.services.jobs import upsert_job_from_source
from teky.services.scoring import excluded_title
from teky.services.title_triage import triage_titles

log = structlog.get_logger()

# Workday needs a title search to stay small, so its boards are left to their own poll.
POLLED = (
    AtsProvider.GREENHOUSE,
    AtsProvider.LEVER,
    AtsProvider.ASHBY,
    AtsProvider.SMARTRECRUITERS,
)
# A job gone from its board this many polls in a row is closed; one miss is often a flaky API.
MISSES_TO_CLOSE = 2
_FETCH_ERRORS = (httpx.HTTPError, RefusedHost, ValueError, KeyError, TypeError)


@dataclass(frozen=True, slots=True)
class PollResult:
    company_id: uuid.UUID
    fetched: int
    triaged: int
    new: int
    closed: int
    error: str | None


def posting_from_ats(job: AtsJob, company_name: str) -> JobPosting:
    return JobPosting(
        company_name=company_name,
        title=job.title,
        apply_url=job.apply_url,
        source=JobSource(job.provider.value),
        external_id=job.job_id,
        url=job.apply_url,
        location=job.location,
        workplace=job.workplace,
        description=job.description_text,
        ats_provider=job.provider,
        ats_job_id=job.job_id,
        posted_at=job.posted_at,
        raw={**job.raw, "via": "board_poll"},
    )


async def poll_due_boards(
    session: AsyncSession,
    http: httpx.AsyncClient,
    llm: LLM,
    settings: Settings,
    prefs: Preferences,
    *,
    now: datetime,
    deadline: float,
) -> list[PollResult]:
    due_before = now - timedelta(hours=settings.board_poll_interval_hours)
    due = list(
        await session.scalars(
            select(Company.id)
            .where(
                Company.watched,
                Company.ats_slug.is_not(None),
                Company.ats_provider.in_(POLLED),
                or_(Company.board_polled_at.is_(None), Company.board_polled_at < due_before),
            )
            .order_by(Company.board_polled_at.asc().nulls_first(), Company.id)
            .limit(settings.board_polls_per_run)
        )
    )
    results: list[PollResult] = []
    for company_id in due:
        if monotonic() > deadline:
            break
        company = await session.get(Company, company_id)
        assert company is not None
        try:
            result = await poll_board(session, http, llm, settings, prefs, company, now=now)
            await session.commit()
        except Exception as exc:
            # Not the board's fault (the model, say), so it isn't counted against it; the board
            # stays due and is tried again next run.
            await session.rollback()
            log.warning("board_poll.failed", company_id=str(company_id), error=str(exc))
            result = PollResult(company_id, 0, 0, 0, 0, error=str(exc) or type(exc).__name__)
        results.append(result)
    return results


async def poll_board(  # noqa: PLR0917
    session: AsyncSession,
    http: httpx.AsyncClient,
    llm: LLM,
    settings: Settings,
    prefs: Preferences,
    company: Company,
    *,
    now: datetime,
) -> PollResult:
    provider, slug = company.ats_provider, company.ats_slug
    assert provider in POLLED
    assert slug is not None
    try:
        listed = {job.job_id: job for job in await fetch_jobs(http, provider, slug)}
    except _FETCH_ERRORS as exc:
        error = _describe(exc)
        company.board_poll_failures += 1
        company.board_poll_error = error
        company.board_polled_at = now
        if company.board_poll_failures >= settings.board_max_failures:
            company.watched = False
        await session.flush()
        log.info("board_poll.fetch_failed", company=company.name, error=error)
        return PollResult(company.id, 0, 0, 0, 0, error=error)

    known = set(
        await session.scalars(
            select(Job.ats_job_id).where(
                Job.ats_provider == provider, Job.ats_job_id.in_(list(listed))
            )
        )
    )
    triage_key = _triage_key(provider, slug, prefs)
    rejected = await _rejected(session, company, triage_key)
    candidates = [
        job
        for job_id, job in listed.items()
        if job_id not in known and job_id not in rejected and not excluded_title(prefs, job.title)
    ]
    relevant: list[AtsJob] = []
    if candidates:
        picked = await triage_titles(
            llm, prefs, [job.title for job in candidates], model=settings.llm_model_fast
        )
        relevant = [job for n, job in enumerate(candidates) if n in picked]
        turned_down = [job.job_id for n, job in enumerate(candidates) if n not in picked]
        if turned_down:
            # Remembered so the same titles aren't sent to the model again every poll.
            record_event(
                session,
                EntityType.COMPANY,
                company.id,
                "board_triaged",
                {"triage": triage_key, "rejected": turned_down},
            )

    # Newest first; the rest are still new next poll and come in then.
    oldest = datetime.min.replace(tzinfo=now.tzinfo)
    relevant.sort(key=lambda job: job.posted_at or oldest, reverse=True)
    for job in relevant[: settings.board_max_new_per_poll]:
        await upsert_job_from_source(
            session, posting_from_ats(await _described(http, job), company.name)
        )

    await session.execute(
        update(Job)
        .where(Job.ats_provider == provider, Job.ats_job_id.in_(list(listed)))
        .values(board_seen_at=now, board_missed_polls=0)
        .execution_options(synchronize_session="fetch")
    )
    # Only jobs this board listed before: one known only from an alert is never closed by it.
    gone = (
        Job.company_id == company.id,
        Job.ats_provider == provider,
        Job.board_seen_at.is_not(None),
        Job.closed_at.is_(None),
        Job.ats_job_id.not_in(list(listed)),
    )
    await session.execute(
        update(Job)
        .where(*gone)
        .values(board_missed_polls=Job.board_missed_polls + 1)
        .execution_options(synchronize_session="fetch")
    )
    # A job someone is applying to stays open: its application carries on regardless.
    under_way = exists().where(
        Application.job_id == Job.id, Application.status != ApplicationStatus.DISCOVERED
    )
    closed = await session.scalars(
        update(Job)
        .where(*gone, Job.board_missed_polls >= MISSES_TO_CLOSE, ~under_way)
        .values(closed_at=now)
        .returning(Job.id)
        .execution_options(synchronize_session="fetch")
    )
    closed_count = len(closed.all())

    company.board_poll_failures = 0
    company.board_poll_error = None
    company.board_polled_at = now
    await session.flush()
    result = PollResult(
        company.id,
        fetched=len(listed),
        triaged=len(candidates),
        new=min(len(relevant), settings.board_max_new_per_poll),
        closed=closed_count,
        error=None,
    )
    log.info("board_poll.done", company=company.name, fetched=result.fetched, new=result.new)
    return result


async def _described(http: httpx.AsyncClient, job: AtsJob) -> AtsJob:
    try:
        return await with_description(http, job)
    except _FETCH_ERRORS as exc:
        # The job is still worth keeping without it; scoring copes with a missing description.
        log.info("board_poll.description_failed", job_id=job.job_id, error=_describe(exc))
        return job


def _triage_key(provider: AtsProvider, slug: str, prefs: Preferences) -> str:
    # Changing what the user is looking for makes every earlier rejection stale.
    asked = [provider.value, slug, prefs.titles, prefs.keywords, prefs.excluded_keywords.title]
    return hashlib.sha256(json.dumps(asked).encode()).hexdigest()[:16]


async def _rejected(session: AsyncSession, company: Company, triage_key: str) -> set[str]:
    batches = await session.scalars(
        select(Event.payload["rejected"]).where(
            Event.entity_type == EntityType.COMPANY,
            Event.entity_id == company.id,
            Event.kind == "board_triaged",
            Event.payload["triage"].astext == triage_key,
        )
    )
    return {job_id for batch in batches for job_id in batch}


def _describe(exc: BaseException) -> str:
    if isinstance(exc, httpx.HTTPStatusError):
        return f"HTTP {exc.response.status_code} from {exc.request.url.host}"
    return (str(exc) or type(exc).__name__)[:500]
