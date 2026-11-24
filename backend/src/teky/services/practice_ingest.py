"""`teky practice ingest`: one pass of the job lists and Adzuna for a practice harness, which runs
no worker. Its jobs are only practised on, so they are linked to their ATS but never scored or
applied to."""

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from itertools import chain, zip_longest
from time import monotonic

import httpx
import structlog
from sqlalchemy import exists, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from teky.config import Settings, secret_value
from teky.db.models import Event, Job
from teky.domain.enums import EntityType
from teky.ingest import adzuna
from teky.llm.base import LLM
from teky.preferences import Preferences
from teky.services import feed_ingest
from teky.services.ats_linking import JOB_WITH_SOURCES, AtsLinker, Linked
from teky.services.practice import QUINN_POOL, fillable

log = structlog.get_logger()

FEEDS_SECONDS = 480
# How far back a job still gets its ATS lookup, so one the cap left out is tried on a later run.
LINK_WINDOW = timedelta(days=7)
# Generic titles of experienced roles at enterprises unlike Maddox's own,
# the forms Quinn meets. Searched with no place, so anywhere in the country.
QUINN_TYPE_TITLES = (
    "Business Analyst",
    "Senior Business Analyst",
    "Business Systems Analyst",
    "Implementation Consultant",
    "Implementation Specialist",
    "ERP Business Analyst",
    "Workday Analyst",
)


@dataclass(frozen=True, slots=True)
class PracticeIngest:
    feeds: list[feed_ingest.FeedResult]
    adzuna: dict[str, int]
    quinn: dict[str, int]
    # Recent jobs with no form to fill that still needed an ATS lookup, how many of those it
    # linked, and how many were left unlooked-up by the per-run cap.
    candidates: int
    linked: int
    skipped: int


async def ingest(
    sessionmaker: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    llm: LLM,
    settings: Settings,
    prefs: Preferences,
    *,
    now: datetime,
) -> PracticeIngest:
    async with sessionmaker() as session:
        feeds = await feed_ingest.run_feeds(
            session, http, llm, settings, prefs, now=now, deadline=monotonic() + FEEDS_SECONDS
        )
    adzuna_counts: dict[str, int] = {}
    quinn: dict[str, int] = {}
    if settings.adzuna_app_id and secret_value(settings.adzuna_app_key):
        adzuna_counts = await adzuna.ingest(sessionmaker, http, settings, prefs)
        # After Maddox's queries: a job both find keeps the last tag it was seen with.
        quinn = await adzuna.run_queries(
            sessionmaker,
            http,
            settings,
            [(title, None) for title in QUINN_TYPE_TITLES],
            tag={"practice_pool": QUINN_POOL},
        )
    else:
        log.info("practice.ingest_no_adzuna_key")
    candidates, linked, skipped = await _link(sessionmaker, http, settings, now=now)
    return PracticeIngest(feeds, adzuna_counts, quinn, candidates, linked, skipped)


async def _link(
    sessionmaker: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    settings: Settings,
    *,
    now: datetime,
) -> tuple[int, int, int]:
    """Look up the company ATS for each recent job with no form to fill, as an ingest run would,
    without the prefilter: a Quinn-type title is what Maddox's preferences rule out. A job the
    cap left out stays a candidate for the next run."""
    async with sessionmaker() as session:
        jobs = list(
            await session.scalars(
                select(Job)
                .options(*JOB_WITH_SOURCES)
                .where(
                    Job.created_at >= now - LINK_WINDOW,
                    Job.closed_at.is_(None),
                    Job.ats_job_id.is_(None),
                    ~exists().where(
                        Event.entity_type == EntityType.JOB,
                        Event.entity_id == Job.id,
                        Event.kind == "ats_resolved",
                    ),
                )
                .order_by(Job.created_at, Job.id)
            )
        )
    linker = AtsLinker(sessionmaker, http=http, settings=settings)
    wanting = [j for j in jobs if not fillable(j)]
    await linker.plan_searches({j.company_id for j in wanting}, now)
    unfillable = [j for j in wanting if await _needs_lookup(j, linker, now)]
    busiest = {cid: rank for rank, cid in enumerate(linker.search_first)}
    # Jobs at a company with a known board go first: one cached search per company and title.
    # Quinn-type jobs arrive last, so they take turns from the front or the cap starves them.
    turns: list[uuid.UUID] = []
    for known in (True, False):
        group = [j for j in unfillable if (await linker.known(j.company) is not None) is known]
        # The cap then reaches the companies with the most jobs to link.
        group.sort(key=lambda j: busiest.get(j.company_id, len(busiest)))
        quinn = [j.id for j in group if _quinn_type(j)]
        rest = [j.id for j in group if not _quinn_type(j)]
        turns += [i for i in chain.from_iterable(zip_longest(quinn, rest)) if i is not None]
    linked = looked_up = moot = skipped = 0
    for job_id in turns:
        try:
            async with sessionmaker() as session:
                job = await session.get_one(Job, job_id, options=JOB_WITH_SOURCES)
            # Discovery for an earlier job may have just ruled this company out, or its board
            # failed earlier this run and would only be skipped again, sending nothing.
            found = await linker.known(job.company)
            if not await _needs_lookup(job, linker, datetime.now(UTC)) or (
                found is not None and linker.board_failed(found)
            ):
                moot += 1
                continue
            # The cap bounds requests and time, so past it only a lookup that the board fetched
            # earlier this run answers with no request still goes ahead, and takes no turn.
            if looked_up >= settings.practice_link_lookups_per_run and not (
                await linker.answerable_unsent(job)
            ):
                skipped += 1
                continue
            before = linker.requests
            # Discovery, or a lookup that failed, always takes a turn.
            charged = True
            try:
                # Rate-limited and retried, so it runs with no transaction open.
                lookup = await linker.lookup(job)
                charged = lookup.checked_at is not None or linker.requests != before
            finally:
                looked_up += charged
            async with sessionmaker() as session, session.begin():
                job = await session.get_one(
                    Job, job_id, options=JOB_WITH_SOURCES, with_for_update=True
                )
                outcome, _ = await linker.link(session, job, lookup)
        except Exception:
            log.exception("practice.link_failed", job_id=str(job_id))
            continue
        linked += outcome is Linked.LINKED
    return len(unfillable), linked, skipped


async def _needs_lookup(job: Job, linker: AtsLinker, now: datetime) -> bool:
    # Otherwise the lookup returns at once, having nothing to search.
    return await linker.known(job.company) is not None or linker.due(job.company, now)


def _quinn_type(job: Job) -> bool:
    return any(s.raw.get("practice_pool") == QUINN_POOL for s in job.sources)
