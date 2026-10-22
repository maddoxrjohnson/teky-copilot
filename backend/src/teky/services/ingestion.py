import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

import httpx
import structlog
from sqlalchemy import ColumnElement, and_, delete, exists, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from sqlalchemy.orm import selectinload

from teky.apply.profile import Profile, ProfileError, load_profile
from teky.ats import (
    AtsJob,
    Found,
    WebSearch,
    discover_ats,
    discovery_due,
    fetch_jobs,
    known_ats,
    record_discovery,
    resolve,
    with_description,
)
from teky.config import Settings, secret_value
from teky.db.locks import Lock
from teky.db.models import Application, Event, Job, JobSourceRecord, holds_job
from teky.domain.applications import ApplicationStatus
from teky.domain.clock import day_start
from teky.domain.enums import (
    ApplicationChannel,
    AtsProvider,
    DescriptionSource,
    EntityType,
    JobSource,
)
from teky.domain.jobs import JobPosting, usable_description
from teky.http import RefusedHost
from teky.ingest.gmail import Mailbox
from teky.ingest.service import ingest_alerts
from teky.llm.base import LLM, LLMError, LLMUnavailable
from teky.network.search import result_urls
from teky.observability.metrics import INGEST_ITEMS, INGEST_RUNS
from teky.preferences import Preferences
from teky.resume.models import MasterResume
from teky.services.descriptions import described
from teky.services.events import record_event
from teky.services.listings import (
    APPLY_PAGE_CHECKED,
    apply_requested,
    carry_request,
    move_to_ats,
    pending_requests,
    relink_due,
)
from teky.services.scoring import describe_candidate, excluded_title, prefilter, score_fit
from teky.services.workflow import (
    channel_for,
    create_application,
    may_auto_apply,
    transition_application,
)
from teky.worker.queue import JobQueue, enqueue_tailor

log = structlog.get_logger()

MAX_ERRORS = 50
# Scoring a job that the model keeps turning away (not one it couldn't reach) stops after this.
MAX_SCORE_ATTEMPTS = 3


_JOB_WITH_SOURCES = [selectinload(Job.company), selectinload(Job.sources)]


@dataclass(slots=True)
class _Lookup:
    """What the network said about a job's ATS listing, to be recorded in one transaction."""

    # Set when the company's careers page and boards were probed this run.
    checked_at: datetime | None = None
    found: Found | None = None
    # Set once a board was searched; match is the listing it resolved to, if any.
    payload: dict[str, Any] | None = None
    match: AtsJob | None = None


class Linked(StrEnum):
    UNMATCHED = "unmatched"
    LINKED = "linked"
    MERGED = "merged"
    # Its listing belongs to another job that already has an application, so neither changes.
    KEPT_APART = "kept_apart"


class RunStatus(StrEnum):
    FINISHED = "finished"
    # Another run held the lock, e.g. a manual run while the scheduled one was going.
    SKIPPED = "skipped"
    FAILED = "failed"


@dataclass(slots=True)
class IngestionCounts:
    emails_listed: int = 0
    emails_already_seen: int = 0
    emails_unrecognized: int = 0
    emails_failed: int = 0
    postings: int = 0
    jobs_considered: int = 0
    ats_matched: int = 0
    duplicates_merged: int = 0
    platform_only: int = 0
    prefiltered: int = 0
    scored: int = 0
    # Scored again once a description came in for a job first scored without one.
    rescored: int = 0
    below_min: int = 0
    # Scored from the title, company and location alone; no application until a description.
    needs_description: int = 0
    jobs_failed: int = 0
    applied: int = 0
    # Applications for jobs the user sent from the extension, whatever their score.
    requested: int = 0
    over_cap: int = 0
    tailor_enqueued: int = 0


@dataclass(slots=True)
class IngestionReport:
    run_id: uuid.UUID = field(default_factory=uuid.uuid4)
    status: RunStatus = RunStatus.FINISHED
    started_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    finished_at: datetime | None = None
    counts: IngestionCounts = field(default_factory=IngestionCounts)
    errors: list[str] = field(default_factory=list)

    def add_error(self, where: str, exc: BaseException) -> None:
        if len(self.errors) < MAX_ERRORS:
            self.errors.append(f"{where}: {type(exc).__name__}: {exc}")

    def payload(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "started_at": self.started_at.isoformat(),
            "finished_at": self.finished_at.isoformat() if self.finished_at else None,
            "counts": asdict(self.counts),
            "errors": self.errors,
        }


async def record_run(
    sessionmaker: async_sessionmaker[AsyncSession], report: IngestionReport
) -> None:
    report.finished_at = report.finished_at or datetime.now(UTC)
    async with sessionmaker() as session, session.begin():
        record_event(session, EntityType.INGEST_RUN, report.run_id, "run", report.payload())
    INGEST_RUNS.labels(report.status).inc()
    for stage, count in asdict(report.counts).items():
        INGEST_ITEMS.labels(stage).inc(count)
    log.info("ingest.run", run_id=str(report.run_id), status=report.status, **asdict(report.counts))


async def run_ingestion(
    sessionmaker: async_sessionmaker[AsyncSession],
    gmail: Mailbox,
    http: httpx.AsyncClient,
    *,
    llm: LLM,
    queue: JobQueue,
    settings: Settings,
    prefs: Preferences,
    master: MasterResume,
) -> IngestionReport:
    report = IngestionReport()
    async with _exclusive(sessionmaker) as acquired:
        if acquired:
            run = _Run(
                sessionmaker,
                http=http,
                llm=llm,
                queue=queue,
                settings=settings,
                prefs=prefs,
                master=master,
                report=report,
            )
            await run.emails(gmail)
            await run.jobs()
            await run.apply()
        else:
            report.status = RunStatus.SKIPPED
    await record_run(sessionmaker, report)
    return report


async def rescore_described(
    sessionmaker: async_sessionmaker[AsyncSession],
    job_id: uuid.UUID,
    http: httpx.AsyncClient,
    *,
    llm: LLM,
    queue: JobQueue,
    settings: Settings,
    prefs: Preferences,
    master: MasterResume,
) -> IngestionReport:
    """Rescore a job whose description just came in and apply the way a pass would, without
    waiting for the next one. Skipped while a pass runs; that pass or the next takes the job."""
    report = IngestionReport()
    async with _exclusive(sessionmaker) as acquired:
        if not acquired:
            report.status = RunStatus.SKIPPED
            return report
        run = _Run(
            sessionmaker,
            http=http,
            llm=llm,
            queue=queue,
            settings=settings,
            prefs=prefs,
            master=master,
            report=report,
        )
        async with sessionmaker() as session:
            due = await session.scalar(select(Job.id).where(Job.id == job_id, _unfinished()))
        if due is not None:
            await run.job(job_id)
        await run.apply()
    report.finished_at = datetime.now(UTC)
    log.info("ingest.rescored", job_id=str(job_id), **asdict(report.counts))
    return report


def _unfinished() -> ColumnElement[bool]:
    # Unscored, scored without the description it has now, or sent an apply page to look up.
    return and_(
        Job.closed_at.is_(None),
        or_(
            and_(
                or_(Job.fit_score.is_(None), and_(Job.fit_provisional.is_(True), described())),
                _score_failures() < MAX_SCORE_ATTEMPTS,
            ),
            relink_due(),
        ),
    )


def _score_failures() -> ColumnElement[int]:
    # Counted per description state, so a job the model kept refusing on its title alone is
    # still tried again once a description comes in.
    return (
        select(func.count())
        .where(
            Event.entity_type == EntityType.JOB,
            Event.entity_id == Job.id,
            Event.kind == "fit_score_failed",
            Event.payload["described"].as_boolean() == described(),
        )
        .scalar_subquery()
    )


@asynccontextmanager
async def _exclusive(sessionmaker: async_sessionmaker[AsyncSession]) -> AsyncIterator[bool]:
    # A session-level lock lives on its connection, so it gets a connection of its own, held for
    # the whole run, in autocommit so that it never sits idle inside a transaction.
    engine: AsyncEngine = sessionmaker.kw["bind"]
    async with engine.connect() as conn:
        await conn.execution_options(isolation_level="AUTOCOMMIT")
        acquired = bool(await conn.scalar(select(func.pg_try_advisory_lock(Lock.INGEST_RUN))))
        try:
            yield acquired
        finally:
            if acquired:
                await conn.scalar(select(func.pg_advisory_unlock(Lock.INGEST_RUN)))


type BoardKey = tuple[AtsProvider, str, str | None]


def _profile(settings: Settings) -> Profile | None:
    # Citizenship and clearance sharpen the fit score, but scoring works without them.
    try:
        return load_profile(settings.profile_path)
    except ProfileError:
        return None


class _Run:
    def __init__(
        self,
        sessionmaker: async_sessionmaker[AsyncSession],
        *,
        http: httpx.AsyncClient,
        llm: LLM,
        queue: JobQueue,
        settings: Settings,
        prefs: Preferences,
        master: MasterResume,
        report: IngestionReport,
    ) -> None:
        self.sessionmaker = sessionmaker
        self.http = http
        self.llm = llm
        self.queue = queue
        self.settings = settings
        self.prefs = prefs
        self.candidate = describe_candidate(master, _profile(settings))
        self.report = report
        self.counts = report.counts
        self.boards: dict[BoardKey, list[AtsJob]] = {}
        # Per company, so its other jobs this run don't each search the web for its board.
        self.discovered: dict[uuid.UUID, Found | None] = {}
        self.web_searches_left = settings.ats_web_searches_per_run

    async def emails(self, gmail: Mailbox) -> None:
        try:
            summary = await ingest_alerts(
                self.sessionmaker, gmail, llm=self.llm, settings=self.settings
            )
        except Exception as exc:
            # Jobs left over from earlier runs still get processed below.
            log.exception("ingest.emails_failed")
            self.report.add_error("emails", exc)
            return
        self.counts.emails_listed = summary.listed
        self.counts.emails_already_seen = summary.already_seen
        self.counts.emails_unrecognized = summary.unrecognized
        self.counts.emails_failed = summary.failed
        self.counts.postings = summary.jobs

    async def jobs(self) -> None:
        # Whichever run brought a job in, this pipeline isn't finished with it until it has a
        # score that took its description into account.
        async with self.sessionmaker() as session:
            pending = list(
                await session.scalars(
                    select(Job.id).where(_unfinished()).order_by(Job.created_at, Job.id)
                )
            )
        for job_id in pending:
            await self.job(job_id)

    async def job(self, job_id: uuid.UUID) -> None:
        self.counts.jobs_considered += 1
        try:
            await self._process(job_id)
        except Exception as exc:
            log.exception("ingest.job_failed", job_id=str(job_id))
            self.counts.jobs_failed += 1
            self.report.add_error(f"job {job_id}", exc)
            async with self.sessionmaker() as session, session.begin():
                record_event(
                    session,
                    EntityType.JOB,
                    job_id,
                    "ingest_failed",
                    {"error": f"{type(exc).__name__}: {exc}"},
                )

    async def _process(self, job_id: uuid.UUID) -> None:
        async with self.sessionmaker() as session:
            job = await session.get_one(Job, job_id, options=_JOB_WITH_SOURCES)
            relink = await session.scalar(select(Job.id).where(Job.id == job_id, relink_due()))
        # A job scored before is back because a description came in, its lookup done, or because
        # the user sent the company's apply page for it, which is worth looking up again.
        previous = job.fit_score
        # Checked before the ATS lookup as well, so a role ruled out by its title costs no
        # requests; the description the ATS adds can still rule it out afterwards.
        rejection = prefilter(self.prefs, job)
        # The lookup is rate-limited and retried, so it runs with no transaction open.
        lookup = (
            await self._lookup(job)
            if rejection is None
            and job.ats_job_id is None
            and (previous is None or relink is not None)
            else None
        )

        async with self.sessionmaker() as session, session.begin():
            job = await session.get_one(
                Job, job_id, options=_JOB_WITH_SOURCES, with_for_update=True
            )
            outcome = Linked.UNMATCHED
            if relink is not None:
                record_event(session, EntityType.JOB, job.id, APPLY_PAGE_CHECKED)
            if lookup is not None:
                outcome, match = await self._link(session, job, lookup)
                if outcome is Linked.MERGED:
                    self.counts.duplicates_merged += 1
                    return
                if relink is not None and outcome is Linked.LINKED:
                    await move_to_ats(session, job)
                rejection = prefilter(self.prefs, job)
                # The alert's title can leave out what the ATS spells out, like "Senior".
                if rejection is None and match and (ats := excluded_title(self.prefs, match.title)):
                    rejection = f"ATS {ats}"
            # The apply page led nowhere new, and the score already read the description.
            relinked_only = relink is not None and previous is not None and not job.fit_provisional
            if relinked_only and outcome is not Linked.LINKED:
                return
            if rejection is not None:
                job.fit_score = 0.0
                job.fit_provisional = False
                record_event(
                    session,
                    EntityType.JOB,
                    job.id,
                    "fit_scored",
                    {"score": 0.0, "rejected": rejection},
                )
                self.counts.prefiltered += 1
                return
            if previous is None and job.ats_job_id is None:
                self.counts.platform_only += 1
            elif previous is None:
                self.counts.ats_matched += 1
        await self._score(job, previous)

    async def _score(self, job: Job, previous: float | None) -> None:
        # Alert emails carry no description, and Teky never opens the boards they link to, so
        # those jobs are scored on title, company and location until the user brings one.
        provisional = not usable_description(job.description)
        # The LLM call runs with no transaction open too; a failure leaves the job unscored for
        # the next run, while the ATS match above is already kept.
        try:
            fit = await score_fit(
                self.llm,
                self.settings.llm_model_fast,
                prefs=self.prefs,
                candidate=self.candidate,
                job=job,
                company=job.company.name,
            )
        except LLMUnavailable:
            raise
        except LLMError as exc:
            # Most likely the same answer every time; after a few, the job is left unscored.
            async with self.sessionmaker() as session, session.begin():
                record_event(
                    session,
                    EntityType.JOB,
                    job.id,
                    "fit_score_failed",
                    {"error": str(exc)[:500], "described": not provisional},
                )
            raise
        async with self.sessionmaker() as session, session.begin():
            # A description that came in while the LLM was busy waits for the next pass.
            stored = await session.scalar(
                update(Job)
                .where(Job.id == job.id, Job.description.is_not_distinct_from(job.description))
                .values(fit_score=fit.score, fit_provisional=provisional)
                .returning(Job.id)
            )
            if stored is None:
                return
            scored = fit.model_dump() | {"provisional": provisional}
            if previous is None:
                record_event(session, EntityType.JOB, job.id, "fit_scored", scored)
            else:
                change = {"from": previous, "to": fit.score, "source": job.description_source}
                record_event(session, EntityType.JOB, job.id, "fit_rescored", scored | change)
        if previous is None:
            self.counts.scored += 1
        else:
            self.counts.rescored += 1
        if provisional:
            self.counts.needs_description += 1
        if fit.score < self.prefs.min_fit_score:
            self.counts.below_min += 1

    def _web_search(self) -> WebSearch | None:
        key = secret_value(self.settings.brave_api_key)
        if key is None or self.web_searches_left <= 0:
            return None

        async def search(query: str) -> list[str]:
            self.web_searches_left -= 1
            return await result_urls(self.http, key, query)

        return search

    async def _lookup(self, job: Job) -> _Lookup:
        lookup = _Lookup()
        now = datetime.now(UTC)
        company = job.company
        if discovery_due(company, settings=self.settings, now=now):
            lookup.checked_at = now
            if company.id not in self.discovered:
                self.discovered[company.id] = await discover_ats(
                    self.http,
                    company.name,
                    company.careers_url,
                    prefer=company.ats_provider,
                    domain=company.domain,
                    postings=await self._postings(job),
                    threshold=self.settings.ats_match_threshold,
                    fetched=self.boards,
                    web_search=self._web_search(),
                )
            found = lookup.found = self.discovered[company.id]
        else:
            found = known_ats(company)
        if found is None or found[0] is AtsProvider.OTHER:
            return lookup
        provider, slug = found
        candidates = await self._board(provider, slug, job.title)
        if not candidates:
            return lookup

        # A company or title the LLM read out of an alert may be made up, so only an exact
        # id or URL may tie it to a listing.
        threshold = 1.0 if _guessed(job) else self.settings.ats_match_threshold
        resolution = resolve(_as_posting(job), candidates, threshold=threshold)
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
                .options(*_JOB_WITH_SOURCES)
                .order_by(Job.created_at.desc(), Job.id)
                .limit(10)
            )
            jobs = [job, *others]
        return [_as_posting(j) for j in jobs if not _guessed(j)]

    async def _link(
        self, session: AsyncSession, job: Job, lookup: _Lookup
    ) -> tuple[Linked, AtsJob | None]:
        if lookup.checked_at is not None:
            record_discovery(job.company, lookup.found, lookup.checked_at)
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

    async def _board(self, provider: AtsProvider, slug: str, title: str) -> list[AtsJob]:
        # Workday boards are searched per title instead of being listed in full.
        search = title if provider is AtsProvider.WORKDAY else None
        key = (provider, slug, search)
        if key not in self.boards:
            try:
                self.boards[key] = await fetch_jobs(self.http, provider, slug, search=search)
            except Exception as exc:
                # Treated as no match: the job still goes through the platform, it just isn't
                # linked to the ATS. Cached so a broken board costs one request per run.
                log.warning("ingest.board_failed", provider=provider, slug=slug, error=str(exc))
                self.boards[key] = []
        return self.boards[key]

    async def _described(self, match: AtsJob) -> AtsJob:
        try:
            return await with_description(self.http, match)
        except (httpx.HTTPError, RefusedHost) as exc:
            log.warning("ingest.description_failed", ats_job_id=match.job_id, error=str(exc))
            return match

    async def apply(self) -> None:
        try:
            await self._create_applications()
            await self._enqueue_tailoring()
        except Exception as exc:
            log.exception("ingest.apply_failed")
            self.report.add_error("apply", exc)

    async def _create_applications(self) -> None:
        # Before the ones Teky picks, so a job the user sent goes on the channel they chose.
        await self._apply_requested()
        now = datetime.now(UTC)
        start_of_day = day_start(now, self.prefs.zone)
        async with self.sessionmaker() as session:
            # One withdrawn for want of a description never went anywhere, so it isn't counted,
            # and nor is one the user sent off themselves.
            used = await session.scalar(
                select(func.count())
                .select_from(Application)
                .where(
                    Application.created_at >= start_of_day,
                    holds_job(),
                    Application.channel != ApplicationChannel.OUTSIDE,
                )
            )
            # Only a job with a description, and a score that read it, can be tailored for.
            eligible = list(
                await session.scalars(
                    select(Job.id)
                    .where(
                        Job.fit_score >= self.prefs.min_fit_score,
                        Job.fit_provisional.is_(False),
                        described(),
                        Job.closed_at.is_(None),
                        may_auto_apply(now=now, settings=self.settings),
                    )
                    .order_by(Job.fit_score.desc(), Job.created_at, Job.id)
                )
            )
        room = max(self.prefs.daily_caps.applications_per_day - (used or 0), 0)
        self.counts.over_cap = max(len(eligible) - room, 0)

        for job_id in eligible[:room]:
            try:
                async with self.sessionmaker() as session, session.begin():
                    await self._apply_to(session, job_id)
            except Exception as exc:
                log.exception("ingest.application_failed", job_id=str(job_id))
                self.report.add_error(f"applying to job {job_id}", exc)

    async def _apply_requested(self) -> None:
        async with self.sessionmaker() as session:
            pending = await pending_requests(session)
        for job_id, payload in pending:
            try:
                async with self.sessionmaker() as session, session.begin():
                    app = await apply_requested(
                        session, job_id, payload, min_fit_score=self.prefs.min_fit_score
                    )
            except Exception as exc:
                log.exception("ingest.requested_failed", job_id=str(job_id))
                self.report.add_error(f"applying to sent job {job_id}", exc)
                continue
            if app is not None:
                self.counts.requested += 1

    async def _apply_to(self, session: AsyncSession, job_id: uuid.UUID) -> None:
        job = await session.get_one(Job, job_id)
        app = await create_application(session, job, channel_for(job))
        if app is None:
            return
        reason = f"fit score {job.fit_score:.2f}"
        await transition_application(
            session, app, ApplicationStatus.MATCHED, reason=reason, actor="ingest"
        )
        self.counts.applied += 1

    async def _enqueue_tailoring(self) -> None:
        # Every matched application, not just today's, so one whose enqueue was lost (Redis down
        # right after the commit) is picked up again. The queue dedupes ones already waiting.
        async with self.sessionmaker() as session:
            matched = list(
                await session.scalars(
                    select(Application.id)
                    .where(Application.status == ApplicationStatus.MATCHED)
                    .order_by(Application.created_at)
                )
            )
        for app_id in matched:
            if await enqueue_tailor(self.queue, app_id):
                self.counts.tailor_enqueued += 1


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
