"""`teky practice ingest`: one pass of the job lists and Adzuna for a practice harness, which runs
no worker. Its jobs are only practised on, so they are linked to their ATS but never scored or
applied to."""

from dataclasses import dataclass
from datetime import datetime
from itertools import chain, zip_longest
from time import monotonic

import httpx
import structlog
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from teky.config import Settings, secret_value
from teky.db.models import Job
from teky.ingest import adzuna
from teky.llm.base import LLM
from teky.preferences import Preferences
from teky.services import feed_ingest
from teky.services.ats_linking import JOB_WITH_SOURCES, AtsLinker, Linked
from teky.services.practice import QUINN_POOL, fillable

log = structlog.get_logger()

FEEDS_SECONDS = 480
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
    # New jobs that had no form to fill, how many of those the ATS lookup linked, and how
    # many were left unlooked-up by the per-run cap.
    unlinked: int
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
        # The database's clock, which stamps the new jobs.
        started = (await session.execute(select(func.clock_timestamp()))).scalar_one()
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
    unlinked, linked, skipped = await _link(sessionmaker, http, settings, since=started)
    return PracticeIngest(feeds, adzuna_counts, quinn, unlinked, linked, skipped)


async def _link(
    sessionmaker: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    settings: Settings,
    *,
    since: datetime,
) -> tuple[int, int, int]:
    """Look up the company ATS for each new job with no form to fill, as an ingest run would,
    without the prefilter: a Quinn-type title is what Maddox's preferences rule out."""
    async with sessionmaker() as session:
        jobs = list(
            await session.scalars(
                select(Job)
                .options(*JOB_WITH_SOURCES)
                .where(Job.created_at >= since, Job.closed_at.is_(None))
                .order_by(Job.created_at, Job.id)
            )
        )
    unfillable = [j for j in jobs if not fillable(j)]
    # Quinn-type jobs arrive last, so they take turns from the front or the cap starves them.
    quinn = [j.id for j in unfillable if _quinn_type(j)]
    rest = [j.id for j in unfillable if not _quinn_type(j)]
    turns = [i for i in chain.from_iterable(zip_longest(quinn, rest)) if i is not None]
    pending = turns[: settings.practice_link_lookups_per_run]
    linker = AtsLinker(sessionmaker, http=http, settings=settings)
    linked = 0
    for job_id in pending:
        try:
            async with sessionmaker() as session:
                job = await session.get_one(Job, job_id, options=JOB_WITH_SOURCES)
            # Rate-limited and retried, so it runs with no transaction open.
            lookup = await linker.lookup(job)
            async with sessionmaker() as session, session.begin():
                job = await session.get_one(
                    Job, job_id, options=JOB_WITH_SOURCES, with_for_update=True
                )
                outcome, _ = await linker.link(session, job, lookup)
        except Exception:
            log.exception("practice.link_failed", job_id=str(job_id))
            continue
        linked += outcome is Linked.LINKED
    return len(unfillable), linked, len(unfillable) - len(pending)


def _quinn_type(job: Job) -> bool:
    return any(s.raw.get("practice_pool") == QUINN_POOL for s in job.sources)
