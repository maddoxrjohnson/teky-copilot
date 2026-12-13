"""`teky practice ingest`: one pass of the job lists and Adzuna for a practice harness, which runs
no worker. Its jobs are only practised on, so they are linked to their ATS but never scored or
applied to."""

import asyncio
import dataclasses
import re
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from itertools import chain, zip_longest
from time import monotonic

import httpx
import structlog
from sqlalchemy import exists, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from teky.ats import workday
from teky.ats.base import AtsJob
from teky.ats.clients import fetch_board, with_description
from teky.config import Settings, secret_value
from teky.db.models import Event, Job
from teky.domain.enums import AtsProvider, EntityType
from teky.http import is_workday_rate_limit, pacer_of
from teky.ingest import adzuna
from teky.llm.base import LLM
from teky.network.brave import BraveBudget
from teky.preferences import Preferences
from teky.services import company_lists, feed_ingest
from teky.services.ats_linking import JOB_WITH_SOURCES, AtsLinker, Linked, Lookup
from teky.services.board_polling import _FETCH_ERRORS, posting_from_ats
from teky.services.company_lists import ListedFirm
from teky.services.jobs import upsert_job_from_source
from teky.services.practice import QUINN_POOL, fillable

log = structlog.get_logger()

FEEDS_SECONDS = 480
BOARDS_SECONDS = 240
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
# Workday boards are searched, not listed whole, so only these two titles are tried on each.
WORKDAY_QUERIES = ("Business Analyst", "Implementation Consultant")
WORKDAY_DETAILS_PER_BOARD = 5


@dataclass(frozen=True, slots=True)
class PracticeIngest:
    feeds: list[feed_ingest.FeedResult]
    adzuna: dict[str, int]
    quinn: dict[str, int]
    # Partner boards read, the Quinn-type jobs they gave, and 1 when Workday firms were left out.
    boards: dict[str, int]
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
    partners: Sequence[ListedFirm] = company_lists.COMPANY_LISTS["implementation_partners"],
    budget: BraveBudget | None = None,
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
    boards = await _quinn_boards(
        sessionmaker, http, settings, partners, now=now, deadline=monotonic() + BOARDS_SECONDS
    )
    candidates, linked, skipped = await _link(sessionmaker, http, settings, now=now, budget=budget)
    return PracticeIngest(feeds, adzuna_counts, quinn, boards, candidates, linked, skipped)


def _words(text: str) -> set[str]:
    return set(re.findall(r"[a-z0-9]+", text.casefold()))


def _quinn_title(title: str) -> bool:
    # A plain word match, so a partner board costs no model call.
    words = _words(title)
    return any(_words(wanted) <= words for wanted in QUINN_TYPE_TITLES)


async def _quinn_boards(
    sessionmaker: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    settings: Settings,
    firms: Sequence[ListedFirm],
    *,
    now: datetime,
    deadline: float,
) -> dict[str, int]:
    """Read each partner board once and keep its Quinn-type jobs, tagged for the quinn pool. Unlike
    a board poll it never closes jobs, watches companies or touches a company's board state."""
    counts = {"boards": 0, "new": 0, "workday_skipped": 0}
    pacer = pacer_of(http)
    # Without a pace file shared with every other caller, Workday's limit can't be kept.
    can_pace = pacer is not None and pacer.path is not None
    accepting = pacer.accepting if pacer is not None else (lambda: False)
    limited = False
    for firm in firms:
        if monotonic() > deadline:
            break
        workday_firm = firm.provider == AtsProvider.WORKDAY
        if workday_firm and limited and pacer is not None:
            # A short cooldown is waited out; only a long one ends the Workday boards.
            limited = not await pacer.wait_out_short_cooldown(
                max_wait=min(120.0, deadline - monotonic())
            )
        if workday_firm and (limited or not can_pace or not await asyncio.to_thread(accepting)):
            if not counts["workday_skipped"]:
                log.info("practice.quinn_boards_workday_skipped", paced=can_pace, limited=limited)
            counts["workday_skipped"] = 1
            continue
        try:
            listed = await _partner_jobs(http, firm, now=now)
        except _FETCH_ERRORS as exc:
            # A Workday 429 is the cooldown's doing, not this board's; the next Workday board
            # waits for it to end.
            limited = limited or (workday_firm and is_workday_rate_limit(exc))
            log.warning("practice.quinn_board_failed", company=firm.name, error=str(exc))
            continue
        counts["boards"] += 1
        try:
            new, rate_limited = await _insert_quinn_jobs(
                sessionmaker, http, settings, firm, listed, deadline=deadline
            )
        except Exception:
            # One board's bad row shouldn't cost the other boards or the linking.
            log.exception("practice.quinn_board_insert_failed", company=firm.name)
            continue
        counts["new"] += new
        limited = limited or rate_limited
    return counts


async def _partner_jobs(
    http: httpx.AsyncClient, firm: ListedFirm, *, now: datetime
) -> list[AtsJob]:
    if firm.provider != AtsProvider.WORKDAY:
        jobs = (await fetch_board(http, firm.provider, firm.slug)).jobs
        return [job for job in jobs if _quinn_title(job.title)]
    found: dict[str, AtsJob] = {}
    for query in WORKDAY_QUERIES:
        # One page each: the shared pace file is what keeps Workday's limit, and a search that
        # reads five pages spends five of its slots.
        search = await workday.search_jobs(http, firm.slug, search=query, now=now, pages=1)
        found.update((job.job_id, job) for job in search.jobs if _quinn_title(job.title))
    return list(found.values())


async def _insert_quinn_jobs(
    sessionmaker: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    settings: Settings,
    firm: ListedFirm,
    listed: list[AtsJob],
    *,
    deadline: float,
) -> tuple[int, bool]:
    # Returns how many came in, and whether Workday's rate limit cut the loop short.
    if not listed:
        return 0, False
    async with sessionmaker() as session:
        known = set(
            await session.scalars(
                select(Job.ats_job_id).where(
                    Job.ats_provider == firm.provider,
                    Job.ats_job_id.in_([job.job_id for job in listed]),
                )
            )
        )
    oldest = datetime.min.replace(tzinfo=UTC)
    fresh = sorted(
        (job for job in listed if job.job_id not in known),
        key=lambda job: job.posted_at or oldest,
        reverse=True,
    )
    cap = settings.board_max_new_per_poll
    if firm.provider == AtsProvider.WORKDAY:
        cap = min(cap, WORKDAY_DETAILS_PER_BOARD)
    inserted = 0
    for n, listing in enumerate(fresh[:cap]):
        if n and monotonic() > deadline:
            break
        job = listing
        try:
            job = await with_description(http, listing)
        except _FETCH_ERRORS as exc:
            if is_workday_rate_limit(exc):
                log.info("practice.quinn_board_rate_limited", company=firm.name, inserted=inserted)
                return inserted, True
            # Still worth keeping; the form is filled from the ATS page, not from this text.
            log.info("practice.quinn_board_description_failed", job_id=job.job_id, error=str(exc))
        posting = posting_from_ats(job, firm.name)
        raw = {**posting.raw, "via": "board_poll", "practice_pool": QUINN_POOL}
        async with sessionmaker() as session, session.begin():
            await upsert_job_from_source(session, dataclasses.replace(posting, raw=raw))
        inserted += 1
    return inserted, False


async def _link(
    sessionmaker: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    settings: Settings,
    *,
    now: datetime,
    budget: BraveBudget | None,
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
    linker = AtsLinker(sessionmaker, http=http, settings=settings, budget=budget)
    wanting = [j for j in jobs if not fillable(j)]
    await linker.plan_searches({j.company_id for j in wanting}, now)
    unfillable = [j for j in wanting if await _needs_lookup(j, linker, now)]
    # Jobs at a company with a known board go first: one cached search per company and title.
    # Quinn-type jobs arrive last, so they take turns from the front or the cap starves them.
    turns: list[uuid.UUID] = []
    for known in (True, False):
        group = [j for j in unfillable if (await linker.known(j.company) is not None) is known]
        # A name variant of a known board is in the full busiest ranking but own-board companies
        # never are, so ranking that group by it would put every variant ahead of them.
        ranking = linker.search_first if known else linker.busiest
        rank = {cid: i for i, cid in enumerate(ranking)}
        # The cap then reaches the companies with the most jobs to link, not just the searched ones.
        group.sort(key=lambda j: rank.get(j.company_id, len(rank)))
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
            if not await _needs_lookup(job, linker, datetime.now(UTC)):
                moot += 1
                continue
            if found is not None and linker.board_failed(found):
                # A rate limit only holds the board back for a while: kept for a second try.
                if linker.board_refused_only(found):
                    linker.refused.append(job_id)
                else:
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
            # Held back with nothing sent: it stays a candidate and took no turn.
            skipped += lookup.rate_limited and not charged
            outcome = await _save_lookup(sessionmaker, linker, job_id, lookup)
        except Exception:
            log.exception("practice.link_failed", job_id=str(job_id))
            continue
        linked += outcome is Linked.LINKED
    retried, unreached = await _retry_refused(sessionmaker, linker, settings, looked_up)
    return len(unfillable), linked + retried, skipped + unreached


async def _retry_refused(
    sessionmaker: async_sessionmaker[AsyncSession],
    linker: AtsLinker,
    settings: Settings,
    looked_up: int,
) -> tuple[int, int]:
    """Tries the jobs a rate limit held back again, through the same pacer, once a short
    cooldown is over. They count against the same cap, and those not reached stay candidates
    for the next run."""
    linked = 0
    refused = list(linker.refused)
    for n, job_id in enumerate(refused):
        if looked_up >= settings.practice_link_lookups_per_run or not await linker.ready_to_retry():
            return linked, len(refused) - n
        try:
            async with sessionmaker() as session:
                job = await session.get_one(Job, job_id, options=JOB_WITH_SOURCES)
            before = linker.requests
            charged = True
            try:
                lookup = await linker.lookup(job, retry=True, again=True)
                charged = lookup.checked_at is not None or linker.requests != before
            finally:
                looked_up += charged
            outcome = await _save_lookup(sessionmaker, linker, job_id, lookup)
        except Exception:
            log.exception("practice.link_failed", job_id=str(job_id))
            continue
        linked += outcome is Linked.LINKED
    return linked, 0


async def _save_lookup(
    sessionmaker: async_sessionmaker[AsyncSession],
    linker: AtsLinker,
    job_id: uuid.UUID,
    lookup: Lookup,
) -> Linked:
    async with sessionmaker() as session, session.begin():
        job = await session.get_one(Job, job_id, options=JOB_WITH_SOURCES, with_for_update=True)
        outcome, _ = await linker.link(session, job, lookup)
    return outcome


async def _needs_lookup(job: Job, linker: AtsLinker, now: datetime) -> bool:
    # Otherwise the lookup returns at once, having nothing to search.
    return await linker.known(job.company) is not None or linker.due(job.company, now)


def _quinn_type(job: Job) -> bool:
    return any(s.raw.get("practice_pool") == QUINN_POOL for s in job.sources)
