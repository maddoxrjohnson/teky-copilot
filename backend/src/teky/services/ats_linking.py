import asyncio
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any

import httpx
import structlog
from sqlalchemy import delete, exists, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import selectinload

from teky.ats import (
    AtsJob,
    DiscoveryDeferred,
    Found,
    Resolution,
    WebSearch,
    discover_ats,
    discovery_due,
    known_ats,
    record_discovery,
    resolve,
)
from teky.ats.clients import CLIENTS, SEARCHED, UNSUPPORTED, Visits
from teky.config import Settings, secret_value
from teky.db.models import Application, Company, Event, Job, JobSourceRecord
from teky.domain.enums import AtsProvider, DescriptionSource, EntityType, JobSource
from teky.domain.jobs import JobPosting, alias_of, company_match_key
from teky.http import RefusedHost, is_workday_rate_limit, pacer_of
from teky.network.brave import BraveBudget, SearchDeferred
from teky.network.search import result_urls
from teky.services.events import record_event
from teky.services.listings import ATS_SEARCH_DEFERRED, LINK_WINDOW, carry_request

log = structlog.get_logger()

JOB_WITH_SOURCES = [selectinload(Job.company), selectinload(Job.sources)]


@dataclass(slots=True)
class Lookup:
    """What the network said about a job's ATS listing, to be recorded in one transaction."""

    # Set when the company's careers page and boards were probed this run.
    checked_at: datetime | None = None
    found: Found | None = None
    # Set once a board was searched; match is the listing it resolved to, if any.
    payload: dict[str, Any] | None = None
    match: AtsJob | None = None
    # The board search hit a Workday rate limit, or its web search was held back or failed, so
    # nothing is known about the job yet.
    rate_limited: bool = False
    # The deferral was the web search alone, which link() leaves a mark of for later runs.
    search_deferred: bool = False
    # A retry that was not made yet: already retried this run, or the pacer is cooling down.
    skipped: bool = False


class Linked(StrEnum):
    UNMATCHED = "unmatched"
    LINKED = "linked"
    MERGED = "merged"
    # Its listing belongs to another job that already has an application, so neither changes.
    KEPT_APART = "kept_apart"


type BoardKey = tuple[AtsProvider, str, str | None]


async def _refused_search(query: str) -> list[str]:
    raise SearchDeferred(query)


class AtsLinker:
    # One per ingestion run, so the board caches and the web search budget last that run.
    def __init__(
        self,
        sessionmaker: async_sessionmaker[AsyncSession],
        *,
        http: httpx.AsyncClient,
        settings: Settings,
        budget: BraveBudget | None = None,
    ) -> None:
        self.sessionmaker = sessionmaker
        self.http = http
        self.settings = settings
        # No budget means no web search is sent.
        self.budget = budget
        self.boards: dict[BoardKey, list[AtsJob]] = {}
        # Kept apart from the boards, which discovery reads: there a failure would look like
        # an empty board.
        self.failed: set[BoardKey] = set()
        # The failed boards among those that hit a Workday rate limit.
        self.rate_limited: set[BoardKey] = set()
        # Boards that had a retried lookup this run: each gets one, the rest wait for a later run.
        self.retried_boards: set[Found] = set()
        # Jobs whose known Workday board refused them this run, in order, for a second try once
        # a short cooldown is over.
        self.refused: list[uuid.UUID] = []
        # A client with no pacer to read means no retry ever runs, which is worth saying once.
        self.no_pacer_logged = False
        self.visits = Visits(http)
        # Board and detail-page fetches sent by lookups, for the practice cap on requests.
        self.requests = 0
        # Per company, so its other jobs this run don't each search the web for its board.
        self.discovered: dict[uuid.UUID, Found | None] = {}
        # Those among them whose discovery hit a Workday rate limit, so their misses mean nothing.
        self.deferred: set[uuid.UUID] = set()
        # Per company, whether an earlier run's discovery was deferred by the web search.
        self._search_deferrals: dict[uuid.UUID, bool] = {}
        self.web_searches_left = settings.ats_web_searches_per_run
        # Set by plan_searches when the day's budget, not the per-run cap, is the tighter limit.
        self.day_bound = False
        # Set by plan_searches: the companies whose lookups the web searches are kept for, busiest
        # first, and those of them that are only due because they keep posting. busiest is the
        # full ranking before that cut, for the practice run's turn order.
        self.search_first: list[uuid.UUID] = []
        self.busiest: list[uuid.UUID] = []
        self.recheck_early: set[uuid.UUID] = set()
        # Companies with a known board, loaded on first use, to find a name variant's board.
        self._boards_by_company: list[tuple[uuid.UUID, str, Found]] | None = None
        self._known: dict[uuid.UUID, Found | None] = {}

    async def plan_searches(self, company_ids: set[uuid.UUID], now: datetime) -> None:
        """Keeps this run's web searches for the companies with the most unlinked recent jobs,
        rather than for whichever lookup reaches the last discovery step first. The full ranking
        is kept too, whatever the search limit."""
        limit = self.settings.ats_web_searches_per_run
        left_today = await self.budget.remaining() if self.budget is not None else 0
        self.day_bound = left_today < limit
        limit = min(limit, left_today)
        self.web_searches_left = limit
        self.search_first, self.busiest, self.recheck_early = [], [], set()
        if not company_ids:
            return
        # Without a key an early recheck would only repeat the probes that found nothing.
        keyed = (
            secret_value(self.settings.brave_api_key) is not None
            and self.budget is not None
            and self.budget.per_day > 0
        )
        busy = timedelta(days=self.settings.ats_busy_recheck_after_days)
        async with self.sessionmaker() as session:
            rows = (
                await session.execute(
                    select(Company, func.count(Job.id), func.max(Job.created_at))
                    .join(Job, Job.company_id == Company.id)
                    .where(
                        Company.id.in_(company_ids),
                        Job.ats_job_id.is_(None),
                        Job.closed_at.is_(None),
                        Job.created_at >= now - LINK_WINDOW,
                        # The prefilter marks a rejected job 0.0; it has nothing to link.
                        or_(Job.fit_score.is_(None), Job.fit_score != 0.0),
                    )
                    .group_by(Company.id)
                )
            ).all()
        eligible: list[tuple[int, datetime, uuid.UUID]] = []
        early: set[uuid.UUID] = set()
        for company, count, newest in rows:
            if known_ats(company) is not None:
                continue
            if not discovery_due(company, settings=self.settings, now=now):
                checked = company.ats_checked_at
                # Checked a while ago, and has posted since.
                if not keyed or checked is None or now - checked < busy or newest <= checked:
                    continue
                early.add(company.id)
            eligible.append((count, newest, company.id))
        eligible.sort(key=lambda e: (-e[0], -e[1].timestamp(), e[2]))
        self.busiest = [cid for _, _, cid in eligible]
        self.search_first = self.busiest[: max(limit, 0)]
        self.recheck_early = early & set(self.search_first)

    def due(self, company: Company, now: datetime) -> bool:
        if discovery_due(company, settings=self.settings, now=now):
            return True
        checked = company.ats_checked_at
        return (
            company.id in self.recheck_early
            and known_ats(company) is None
            and checked is not None
            and now - checked >= timedelta(days=self.settings.ats_busy_recheck_after_days)
        )

    def _web_search(self, company_id: uuid.UUID) -> WebSearch | None:
        key = secret_value(self.settings.brave_api_key)
        # A copy with no daily share is like one with no key: a deferral would wait forever.
        if key is None or self.budget is None or self.budget.per_day <= 0:
            return None
        if self.web_searches_left <= 0:
            # Out of the day's budget, the company's discovery is deferred rather than recorded.
            return _refused_search if self.day_bound else None
        # Searches planned for companies not yet looked up are held back from the others, and
        # fall through once those companies have had their turn.
        if company_id not in self.search_first:
            held = sum(1 for c in self.search_first if c not in self.discovered)
            if self.web_searches_left <= held:
                return None

        async def search(query: str) -> list[str]:
            self.web_searches_left -= 1
            return await result_urls(self.http, key, query, budget=self.budget)

        return search

    async def known(self, company: Company) -> Found | None:
        """The company's own board, or else that of the one company whose name is the same firm
        ('Acme Labs Careers' for 'Acme Labs'). The variant row itself stays as it is."""
        found = known_ats(company)
        # A board of its own that Teky can't read still says where the company hires.
        if found is not None or company.ats_provider is not None:
            return found
        if company.id not in self._known:
            if self._boards_by_company is None:
                async with self.sessionmaker() as session:
                    rows = await session.scalars(
                        select(Company).where(
                            Company.ats_provider.is_not(None), Company.ats_slug.is_not(None)
                        )
                    )
                    self._boards_by_company = [
                        (c.id, company_match_key(c.name), board)
                        for c in rows
                        if (board := known_ats(c))
                    ]
            self._known[company.id] = alias_of(
                company.name,
                ((key, board) for cid, key, board in self._boards_by_company if cid != company.id),
            )
        return self._known[company.id]

    async def answerable_unsent(self, job: Job) -> bool:
        """Whether looking this job up would send nothing: its board was already listed this run
        and the listing it matches, if any, carries its description."""
        if self.due(job.company, datetime.now(UTC)):
            return False
        found = await self.known(job.company)
        if found is None or found[0] in UNSUPPORTED:
            return False
        candidates = self.boards.get(self._board_key(*found, job.title))
        if candidates is None:
            return False
        match = self._resolve(job, candidates).job
        return match is None or not _fetches_details(match)

    async def lookup(self, job: Job, *, retry: bool = False, again: bool = False) -> Lookup:
        """With retry, only a known Workday board is searched again after a rate limit, and a
        company with no board known is discovered again. With again, a retry that follows this
        run's own rate limit, which the board's one retry per run doesn't count."""
        # Without a pacer there is no telling when Workday accepts again, so the retry is over.
        if retry and not self._paced():
            return Lookup()
        return await self._lookup(job, retry=retry, again=again)

    async def ready_to_retry(self, max_wait: float = 120.0) -> bool:
        """Waits out a short Workday cooldown, for a second try at the jobs it refused."""
        pacer = pacer_of(self.http)
        return pacer is not None and await pacer.wait_out_short_cooldown(max_wait=max_wait)

    async def _lookup(self, job: Job, *, retry: bool, again: bool = False) -> Lookup:
        lookup = Lookup()
        now = datetime.now(UTC)
        company = job.company
        found = known_ats(company)
        # A retry also rediscovers a company whose discovery was cut short by a rate limit.
        if self.due(company, now) and (not retry or found is None):
            if not await self._discover(job, lookup, now, retry=retry):
                return lookup
            found = lookup.found
        # A name variant's own discovery goes first: the alias is only a guess from the name.
        if found is None:
            found = await self.known(company)
        # No Workday board to retry any more, so the retry is over with nothing found.
        if retry and (found is None or found[0] != AtsProvider.WORKDAY):
            return lookup
        if again and found is not None:
            # Else the board would answer from this run's failure without sending anything.
            key = self._board_key(*found, job.title)
            self.failed.discard(key)
            self.rate_limited.discard(key)
        elif retry and not await self._retryable(found):
            lookup.skipped = True
            return lookup
        if found is None or found[0] in UNSUPPORTED:
            return lookup
        provider, slug = found
        candidates = await self._board(provider, slug, job.title)
        if not candidates:
            key = self._board_key(provider, slug, job.title)
            lookup.rate_limited = key in self.rate_limited
            if lookup.rate_limited:
                self.refused.append(job.id)
            # A board that failed to load says nothing about this title, so it is tried again.
            if key not in self.failed:
                lookup.payload = {
                    "provider": provider,
                    "slug": slug,
                    "ats_job_id": None,
                    "confidence": 0.0,
                    "reasons": ["no listing with this title"],
                }
            return lookup

        resolution = self._resolve(job, candidates)
        lookup.payload = {
            "provider": provider,
            "slug": slug,
            "ats_job_id": resolution.job.job_id if resolution.job else None,
            "confidence": resolution.confidence,
            "reasons": list(resolution.reasons),
        }
        if resolution.job is not None:
            lookup.match = await self._described(resolution.job)
        return lookup

    async def _discover(self, job: Job, lookup: Lookup, now: datetime, *, retry: bool) -> bool:
        """Fills in the lookup from the company's discovery. False when that is as far as the
        lookup goes: a retry not made yet, or a Workday rate limit that left the company
        unchecked."""
        company = job.company
        if company.id in self.deferred:
            # A deferral means the pacer stopped accepting, so a retry is simply not made yet.
            if retry:
                lookup.skipped = True
            else:
                lookup.rate_limited = True
            return False
        if company.id not in self.discovered:
            if retry and not await self._pacer_accepting():
                lookup.skipped = True
                return False
            web_search = self._web_search(company.id)
            # Its search would be refused again, so the probes before it would be sent for
            # nothing on every run: a retry waits for a run with a search to spare, and so
            # does a company whose discovery an earlier run already deferred.
            if web_search is _refused_search and (
                retry or await self._search_deferred_before(company)
            ):
                self.deferred.add(company.id)
                if retry:
                    lookup.skipped = True
                else:
                    lookup.rate_limited = True
                return False
            try:
                self.discovered[company.id] = await discover_ats(
                    self.http,
                    company.name,
                    company.careers_url,
                    prefer=company.ats_provider,
                    domain=company.domain,
                    postings=await self._postings(job),
                    threshold=self.settings.ats_match_threshold,
                    fetched=self.boards,
                    web_search=web_search,
                    visits=self.visits,
                )
            except DiscoveryDeferred as exc:
                self.discovered[company.id] = None
                lookup.search_deferred = exc.search
                self.deferred.add(company.id)
                # Discovery sent requests, which the practice cap counts.
                self.requests += 1
                lookup.rate_limited = True
                return False
        lookup.checked_at = now
        lookup.found = self.discovered[company.id]
        return True

    async def _search_deferred_before(self, company: Company) -> bool:
        if company.id not in self._search_deferrals:
            marks = [
                Event.entity_type == EntityType.COMPANY,
                Event.entity_id == company.id,
                Event.kind == ATS_SEARCH_DEFERRED,
            ]
            # A discovery recorded since then settled the question.
            if company.ats_checked_at is not None:
                marks.append(Event.created_at > company.ats_checked_at)
            query = select(exists().where(*marks))
            async with self.sessionmaker() as session:
                self._search_deferrals[company.id] = bool(await session.scalar(query))
        return self._search_deferrals[company.id]

    async def _retryable(self, found: Found | None) -> bool:
        if found is None or found in self.retried_boards:
            return False
        # Per job rather than per run, so a 429 on this retry stops the rest.
        if not await self._pacer_accepting():
            return False
        self.retried_boards.add(found)
        return True

    def _paced(self) -> bool:
        if pacer_of(self.http) is not None:
            return True
        if not self.no_pacer_logged:
            log.warning("ingest.retry_without_pacer")
            self.no_pacer_logged = True
        return False

    async def _pacer_accepting(self) -> bool:
        pacer = pacer_of(self.http)
        return pacer is not None and await asyncio.to_thread(pacer.accepting)

    def _resolve(self, job: Job, candidates: list[AtsJob]) -> Resolution:
        # A company or title the LLM read out of an alert may be made up, so only an exact
        # id or URL may tie it to a listing.
        threshold = 1.0 if _guessed(job) else self.settings.ats_match_threshold
        return resolve(_as_posting(job), candidates, threshold=threshold)

    async def _postings(self, job: Job) -> list[JobPosting]:
        # What a board has to list to show it's this company's: its jobs not yet tied to one,
        # this one first. Guessed ones are left out, since they'd vouch for a stranger's board.
        async with self.sessionmaker() as session:
            others = await session.scalars(
                select(Job)
                .where(
                    Job.company_id == job.company_id,
                    Job.id != job.id,
                    Job.ats_job_id.is_(None),
                    Job.closed_at.is_(None),
                )
                .options(*JOB_WITH_SOURCES)
                .order_by(Job.created_at.desc(), Job.id)
                .limit(10)
            )
            jobs = [job, *others]
        return [_as_posting(j) for j in jobs if not _guessed(j)]

    async def link(
        self, session: AsyncSession, job: Job, lookup: Lookup
    ) -> tuple[Linked, AtsJob | None]:
        unclaimed = job.company.watch_source is None
        if lookup.search_deferred:
            record_event(session, EntityType.COMPANY, job.company_id, ATS_SEARCH_DEFERRED)
        if lookup.checked_at is not None:
            record_discovery(job.company, lookup.found, lookup.checked_at)
        # A board found through an aggregator's job is watched under that name, unless someone
        # already decided about the company.
        found_through = _found_only_through(job)
        if unclaimed and found_through and known_ats(job.company):
            job.company.watched = True
            job.company.watch_source = found_through
        # Linked by someone else while the lookup ran, so what it found is already moot.
        if lookup.payload is None or job.ats_job_id is not None:
            return Linked.UNMATCHED, None
        payload, match = lookup.payload, lookup.match
        if match is None:
            record_event(
                session, EntityType.JOB, job.id, "ats_resolved", payload | {"outcome": "unmatched"}
            )
            return Linked.UNMATCHED, None

        twin = await session.scalar(
            select(Job).where(
                Job.ats_provider == match.provider, Job.ats_job_id == match.job_id, Job.id != job.id
            )
        )
        if twin is None:
            outcome, owner = Linked.LINKED, job.id
            job.ats_provider = match.provider
            job.ats_job_id = match.job_id
            job.apply_url = match.apply_url
            if match.description_text:
                job.description = match.description_text
                job.description_source = DescriptionSource.ATS
            job.posted_at = job.posted_at or match.posted_at
            await session.flush()
        elif await _merge(session, job, twin):
            outcome, owner = Linked.MERGED, twin.id
        else:
            outcome, owner = Linked.KEPT_APART, job.id
            payload["duplicate_of"] = str(twin.id)
        record_event(session, EntityType.JOB, owner, "ats_resolved", payload | {"outcome": outcome})
        return outcome, match

    def board_failed(self, found: Found) -> bool:
        """Whether a board at this company failed to load this run, for any title: a searched
        board that failed for one title (often a rate limit or robots.txt) fails for the rest."""
        return any(key[:2] == found and key not in self.boards for key in self.failed)

    def board_refused_only(self, found: Found) -> bool:
        """Whether a board failed to load this run only from Workday's rate limit, which a
        short wait can undo."""
        failed = [key for key in self.failed if key[:2] == found and key not in self.boards]
        return bool(failed) and all(key in self.rate_limited for key in failed)

    @staticmethod
    def _board_key(provider: AtsProvider, slug: str, title: str) -> BoardKey:
        # Workday, iCIMS, SuccessFactors, Taleo and Oracle boards are searched per title instead
        # of being listed in full.
        return provider, slug, title if provider in SEARCHED else None

    async def _board(self, provider: AtsProvider, slug: str, title: str) -> list[AtsJob]:
        key = self._board_key(provider, slug, title)
        search = key[2]
        # Discovery may have read it since.
        if key in self.failed and key not in self.boards:
            return []
        if key not in self.boards:
            self.requests += 1
            try:
                self.boards[key] = await self.visits.jobs(provider, slug, search=search)
            except Exception as exc:
                # Treated as no match: the job still goes through the platform, it just isn't
                # linked to the ATS. Remembered so a broken board costs its company one request
                # per run.
                log.warning("ingest.board_failed", provider=provider, slug=slug, error=str(exc))
                self.failed.add(key)
                if is_workday_rate_limit(exc):
                    self.rate_limited.add(key)
                return []
        return self.boards[key]

    async def _described(self, match: AtsJob) -> AtsJob:
        if _fetches_details(match):
            self.requests += 1
        try:
            return await self.visits.described(match)
        except (httpx.HTTPError, RefusedHost) as exc:
            log.warning("ingest.description_failed", ats_job_id=match.job_id, error=str(exc))
            return match


def _fetches_details(match: AtsJob) -> bool:
    return not match.description_text and CLIENTS[match.provider].details is not None


# The watch_source a board found through each aggregator's jobs gets.
_AGGREGATED = {JobSource.ADZUNA: "adzuna", JobSource.AGGREGATOR: "feed"}


def _found_only_through(job: Job) -> str | None:
    sources = {s.source for s in job.sources}
    return _AGGREGATED.get(sources.pop()) if len(sources) == 1 else None


def _guessed(job: Job) -> bool:
    return bool(job.sources) and all(s.raw.get("confidence") == "low" for s in job.sources)


def _as_posting(job: Job) -> JobPosting:
    seen = job.sources[0] if job.sources else None
    return JobPosting(
        company_name=job.company.name,
        title=job.title,
        apply_url=job.apply_url,
        source=seen.source if seen else JobSource.MANUAL,
        external_id=seen.external_id if seen else str(job.id),
        url=seen.url if seen else job.apply_url,
        location=job.location,
        workplace=job.workplace,
        posted_at=job.posted_at,
    )


async def _merge(session: AsyncSession, duplicate: Job, keeper: Job) -> bool:
    # The ATS says both rows are one listing, e.g. alerts that spelled the title differently.
    if await session.scalar(select(exists().where(Application.job_id == duplicate.id))):
        return False
    await session.execute(
        update(JobSourceRecord)
        .where(JobSourceRecord.job_id == duplicate.id)
        .values(job_id=keeper.id)
    )
    record_event(session, EntityType.JOB, keeper.id, "merged", {"duplicate_id": str(duplicate.id)})
    await carry_request(session, duplicate.id, keeper.id)
    # A bulk delete: deleting through the ORM would null out the sources it still has loaded.
    await session.execute(delete(Job).where(Job.id == duplicate.id))
    return True
