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

from teky.ats import icims, successfactors, taleo, workday
from teky.ats.base import AtsJob, BoardListing, BoardNotFound, search_text
from teky.ats.clients import SEARCHED, fetch_board, with_description
from teky.config import Settings
from teky.db.models import Application, Company, Event, Job
from teky.domain.applications import ApplicationStatus
from teky.domain.enums import AtsProvider, EntityType, JobSource
from teky.domain.jobs import JobPosting
from teky.http import RefusedHost
from teky.llm.base import LLM, LLMUnavailable
from teky.preferences import Preferences
from teky.services.events import record_event
from teky.services.jobs import upsert_job_from_source
from teky.services.scoring import excluded_title
from teky.services.title_triage import triage_titles

log = structlog.get_logger()

# Workday, iCIMS, SuccessFactors and Taleo boards can hold thousands of jobs, so they are polled
# by title search, not listed whole.
POLLED = (
    AtsProvider.GREENHOUSE,
    AtsProvider.LEVER,
    AtsProvider.ASHBY,
    AtsProvider.SMARTRECRUITERS,
    AtsProvider.WORKDAY,
    AtsProvider.ICIMS,
    AtsProvider.SUCCESSFACTORS,
    AtsProvider.TALEO,
)
# Those boards are searched once per title or keyword; this bounds the requests to one host.
MAX_TITLE_SEARCHES = 8
# A job gone from its board this many polls in a row is closed; one miss is often a flaky API.
MISSES_TO_CLOSE = 2
# The clients parse as they fetch, so a board in a shape they don't expect fails here too.
_FETCH_ERRORS = (
    httpx.HTTPError,
    RefusedHost,
    BoardNotFound,
    AttributeError,
    KeyError,
    TypeError,
    ValueError,
)
# A board read through its web pages, one per poll.
Site = icims.Site | successfactors.Site | taleo.Site
# Shown on the watchlist for a poll that failed on Teky's side rather than the board's.
INTERNAL_ERROR = "Teky error while polling: "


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
            result = await poll_board(
                session, http, llm, settings, prefs, company, now=now, deadline=deadline
            )
            await session.commit()
        except Exception as exc:
            # Not the board's fault, so it isn't counted against it. It still waits for its next
            # turn, or a poll that always fails would go first every run and pay for triage again;
            # only a model outage leaves it due, since nothing was spent.
            await session.rollback()
            log.warning("board_poll.failed", company_id=str(company_id), error=str(exc))
            error = _describe(exc)
            values: dict[str, object] = {"board_poll_error": INTERNAL_ERROR + error}
            if not isinstance(exc, LLMUnavailable):
                values["board_polled_at"] = now
            await session.execute(update(Company).where(Company.id == company_id).values(values))
            await session.commit()
            result = PollResult(company_id, 0, 0, 0, 0, error=error)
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
    deadline: float = float("inf"),
) -> PollResult:
    provider, slug = company.ats_provider, company.ats_slug
    assert provider in POLLED
    assert slug is not None
    # Only jobs this board listed before: one known only from an alert is never closed by it.
    on_board = (
        Job.company_id == company.id,
        Job.ats_provider == provider,
        Job.board_seen_at.is_not(None),
        Job.closed_at.is_(None),
    )
    try:
        # One per poll, so the board's robots.txt and sitemap are read once.
        site: Site | None = None
        if provider is AtsProvider.ICIMS:
            site = icims.Site(http, slug)
        elif provider is AtsProvider.SUCCESSFACTORS:
            site = successfactors.Site(http, slug)
        elif provider is AtsProvider.TALEO:
            site = taleo.Site(http, slug)
        listing = await _fetch_listing(http, company, prefs, now, deadline, site)
    except _FETCH_ERRORS as exc:
        return await _fetch_failed(session, settings, company, _describe(exc), now=now)
    listed = {job.job_id: job for job in listing.jobs}
    if listing.complete and not listed and await session.scalar(select(exists().where(*on_board))):
        # A board doesn't usually empty out at once; an API that briefly answers with nothing
        # would otherwise close every job on it.
        return await _fetch_failed(session, settings, company, "board returned no jobs", now=now)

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
    inserted = 0
    for n, job in enumerate(relevant[: settings.board_max_new_per_poll]):
        # Each one is a page fetch; past the deadline the rest wait for the next poll.
        if n and monotonic() > deadline:
            break
        await upsert_job_from_source(
            session, posting_from_ats(await _described(http, job, site), company.name)
        )
        inserted += 1

    still_listed = (Job.ats_provider == provider, Job.ats_job_id.in_(list(listed)))
    # Misses are only counted on jobs that can be closed, so enough of them on a closed job
    # means the poller closed it, and its coming back undoes that.
    await session.execute(
        update(Job)
        .where(
            *still_listed,
            Job.closed_at.is_not(None),
            Job.board_missed_polls >= MISSES_TO_CLOSE,
        )
        .values(closed_at=None)
        .execution_options(synchronize_session="fetch")
    )
    await session.execute(
        update(Job)
        .where(*still_listed)
        .values(board_seen_at=now, board_missed_polls=0)
        .execution_options(synchronize_session="fetch")
    )
    closed_count = 0
    if listing.complete:
        # A job someone is applying to stays open: its application carries on regardless.
        under_way = exists().where(
            Application.job_id == Job.id, Application.status != ApplicationStatus.DISCOVERED
        )
        gone = (*on_board, Job.ats_job_id.not_in(list(listed)), ~under_way)
        await session.execute(
            update(Job)
            .where(*gone)
            .values(board_missed_polls=Job.board_missed_polls + 1)
            .execution_options(synchronize_session="fetch")
        )
        closed = await session.scalars(
            update(Job)
            .where(*gone, Job.board_missed_polls >= MISSES_TO_CLOSE)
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
        new=inserted,
        closed=closed_count,
        error=None,
    )
    log.info("board_poll.done", company=company.name, fetched=result.fetched, new=result.new)
    return result


async def _fetch_listing(  # noqa: PLR0912, PLR0917
    http: httpx.AsyncClient,
    company: Company,
    prefs: Preferences,
    now: datetime,
    deadline: float,
    site: Site | None,
) -> BoardListing:
    provider, slug = company.ats_provider, company.ats_slug
    assert provider is not None
    assert slug is not None
    if provider not in SEARCHED:
        return await fetch_board(http, provider, slug)
    queries = _title_queries(prefs)
    if not queries:
        # An empty search would list the whole board, so none is sent.
        log.warning(f"board_poll.{provider.value}_no_queries", company=company.name)
        return BoardListing([], complete=False)
    merged: dict[str, AtsJob] = {}
    for n, query in enumerate(queries):
        # Many searches can outlast the run; keep what's found rather than lose the poll.
        if n and monotonic() > deadline:
            break
        found: workday.Search | icims.Search | successfactors.Search | taleo.Search
        if provider is AtsProvider.WORKDAY:
            found = await workday.search_jobs(http, slug, search=query, now=now)
            if found.capped:
                log.info(
                    "board_poll.workday_capped",
                    company=company.name,
                    search=query,
                    total=found.total,
                )
        elif isinstance(site, successfactors.Site):
            found = await successfactors.search_jobs(http, slug, search=query, site=site)
            if found.capped:
                log.info("board_poll.successfactors_capped", company=company.name, search=query)
        elif isinstance(site, taleo.Site):
            found = await taleo.search_jobs(http, slug, search=query, site=site)
            if found.capped:
                log.info("board_poll.taleo_capped", company=company.name, search=query)
        else:
            found = await icims.search_jobs(http, slug, search=query, site=site)
            if found.capped:
                log.info("board_poll.icims_capped", company=company.name, search=query)
        for job in found.jobs:
            merged.setdefault(job.job_id, job)
    # Searches only cover the titles asked for, so a job missing from them isn't gone.
    return BoardListing(list(merged.values()), complete=False)


def _title_queries(prefs: Preferences) -> list[str]:
    queries: dict[str, str] = {}
    for text in (*prefs.titles, *prefs.keywords):
        query = search_text(text)
        if query:
            queries.setdefault(query.casefold(), query)
    return list(queries.values())[:MAX_TITLE_SEARCHES]


async def _fetch_failed(
    session: AsyncSession, settings: Settings, company: Company, error: str, *, now: datetime
) -> PollResult:
    company.board_poll_failures += 1
    company.board_poll_error = error
    company.board_polled_at = now
    if company.board_poll_failures >= settings.board_max_failures:
        company.watched = False
    await session.flush()
    log.info("board_poll.fetch_failed", company=company.name, error=error)
    return PollResult(company.id, 0, 0, 0, 0, error=error)


async def _described(http: httpx.AsyncClient, job: AtsJob, site: Site | None) -> AtsJob:
    try:
        if isinstance(site, icims.Site) and not job.description_text:
            return await icims.fetch_details(http, job, site=site)
        if isinstance(site, successfactors.Site) and not job.description_text:
            return await successfactors.fetch_details(http, job, site=site)
        if isinstance(site, taleo.Site) and not job.description_text:
            return await taleo.fetch_details(http, job, site=site)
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
