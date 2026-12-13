import asyncio
import uuid
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from time import monotonic
from typing import Any

import httpx
import structlog
from sqlalchemy import ColumnElement, and_, exists, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import load_only, selectinload

from teky.apply.profile import Profile, ProfileError, load_profile
from teky.config import Settings
from teky.db.locks import Lock, advisory_lock
from teky.db.models import Application, Event, Job, JobRating, JobSourceRecord, holds_job
from teky.domain.applications import ApplicationStatus
from teky.domain.clock import day_start
from teky.domain.enums import ApplicationChannel, DescriptionSource, EntityType
from teky.ingest.gmail import Mailbox
from teky.ingest.service import ingest_alerts
from teky.llm.base import LLM, LLMError, LLMUnavailable
from teky.network.brave import BraveBudget
from teky.observability.metrics import INGEST_ITEMS, INGEST_RUNS
from teky.preferences import Preferences
from teky.queue import JobQueue, enqueue_tailor
from teky.resume.models import MasterResume
from teky.services.ats_linking import JOB_WITH_SOURCES, AtsLinker, Linked, Lookup
from teky.services.descriptions import described
from teky.services.events import record_event
from teky.services.listings import (
    APPLY_PAGE_CHECKED,
    ATS_RATE_LIMITED,
    ATS_RETRIED,
    LINK_WINDOW,
    SENT,
    apply_requested,
    move_to_ats,
    pending_requests,
    rate_limit_retry_due,
    relink_due,
)
from teky.services.scoring import (
    describe_candidate,
    excluded_title,
    internship,
    prefilter,
    score_fit,
)
from teky.services.workflow import (
    channel_for,
    create_application,
    may_auto_apply,
    needs_company_link,
    transition_application,
)

log = structlog.get_logger()

MAX_ERRORS = 50
# Scoring a job that the model keeps turning away (not one it couldn't reach) stops after this.
MAX_SCORE_ATTEMPTS = 3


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
    # Still pending when the run's time budget ran out; the next run takes them.
    deferred: int = 0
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
    # False when preferences switch alert emails off, so no mail was looked for.
    alert_emails: bool = True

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
            "alert_emails": self.alert_emails,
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
    gmail: Mailbox | None,
    http: httpx.AsyncClient,
    *,
    llm: LLM,
    queue: JobQueue,
    settings: Settings,
    prefs: Preferences,
    master: MasterResume,
    budget: BraveBudget | None = None,
    gmail_error: Exception | None = None,
) -> IngestionReport:
    # Without a mailbox the run still scores and applies to the jobs that came in some other
    # way, such as a board poll; gmail_error says why there is none.
    report = IngestionReport(alert_emails=prefs.discovery.alert_emails)
    if gmail_error is not None:
        report.add_error("gmail", gmail_error)
    try:
        async with advisory_lock(sessionmaker, Lock.INGEST_RUN) as acquired:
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
                    budget=budget,
                )
                deadline = monotonic() + settings.ingest_budget_seconds
                if gmail is not None and report.alert_emails:
                    await run.emails(gmail)
                await run.jobs(deadline)
                await run.apply()
            else:
                report.status = RunStatus.SKIPPED
    except asyncio.CancelledError:
        # The worker's hard timeout or a restart; without this the run would leave no trace.
        report.status = RunStatus.FAILED
        report.errors.append("run: cancelled before it finished (worker time limit or restart)")
        try:
            await record_run(sessionmaker, report)
        except Exception:
            log.exception("ingest.record_failed", run_id=str(report.run_id))
        raise
    await record_run(sessionmaker, report)
    return report


def reject_job(session: AsyncSession, job: Job, reason: str) -> None:
    # The Rate page, the review queue and the source report all key on this event.
    job.fit_score = 0.0
    job.fit_provisional = False
    record_event(session, EntityType.JOB, job.id, "fit_scored", {"score": 0.0, "rejected": reason})


async def reprefilter(
    session: AsyncSession, prefs: Preferences, *, apply: bool
) -> list[tuple[uuid.UUID, str]]:
    """The scored jobs the prefilter would now reject, zeroed only when `apply`; none deleted."""
    jobs = await session.scalars(select(Job).where(Job.fit_score > 0).options(*JOB_WITH_SOURCES))
    rejected = []
    for job in jobs.all():
        if reason := prefilter(prefs, job, internship=internship(job)):
            rejected.append((job.id, reason))
            if apply:
                reject_job(session, job, reason)
    return rejected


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
    budget: BraveBudget | None = None,
) -> IngestionReport:
    """Rescore a job whose description just came in and apply the way a pass would, without
    waiting for the next one. Skipped while a pass runs; that pass or the next takes the job."""
    report = IngestionReport()
    async with advisory_lock(sessionmaker, Lock.INGEST_RUN) as acquired:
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
            budget=budget,
        )
        async with sessionmaker() as session:
            due = await session.scalar(select(Job.id).where(Job.id == job_id, _unfinished()))
        if due is not None:
            await run.job(job_id)
        await run.apply()
    report.finished_at = datetime.now(UTC)
    log.info("ingest.rescored", job_id=str(job_id), **asdict(report.counts))
    return report


def note_rate_limit(session: AsyncSession, job: Job, lookup: Lookup, *, retried: bool) -> None:
    if retried:
        record_event(session, EntityType.JOB, job.id, ATS_RETRIED)
    # Only a job young enough to be retried is worth the event.
    if lookup.rate_limited and (job.posted_at or job.created_at) >= datetime.now(UTC) - LINK_WINDOW:
        record_event(session, EntityType.JOB, job.id, ATS_RATE_LIMITED)


def _unfinished() -> ColumnElement[bool]:
    # Unscored, scored without the description it has now, sent an apply page to look up, or
    # looked up while Workday was rate limiting.
    return and_(
        Job.closed_at.is_(None),
        or_(_score_due(), relink_due(), rate_limit_retry_due(datetime.now(UTC))),
    )


def _score_due() -> ColumnElement[bool]:
    return and_(
        or_(Job.fit_score.is_(None), and_(Job.fit_provisional.is_(True), described())),
        _score_failures() < MAX_SCORE_ATTEMPTS,
    )


def _users() -> ColumnElement[bool]:
    # What the user sent or pasted queued its own rescore, which is skipped while a run holds the
    # lock; behind a backlog the run's budget could defer it run after run. NULL for a job with no
    # description source, which sorts first under DESC unless coalesced.
    return or_(
        exists().where(
            Event.entity_type == EntityType.JOB, Event.entity_id == Job.id, Event.kind == SENT
        ),
        Job.description_source.in_((DescriptionSource.EXTENSION, DescriptionSource.PASTED)),
        relink_due(),
    )


def _rated_rescore() -> ColumnElement[bool]:
    # A bulk rescore would otherwise hold the ratings check back for runs behind the backlog.
    return and_(
        exists().where(JobRating.job_id == Job.id),
        Job.fit_score.is_not(None),
        _score_due(),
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
        budget: BraveBudget | None = None,
    ) -> None:
        self.sessionmaker = sessionmaker
        self.llm = llm
        self.queue = queue
        self.settings = settings
        self.prefs = prefs
        self.candidate = describe_candidate(master, _profile(settings))
        self.report = report
        self.counts = report.counts
        self.ats = AtsLinker(sessionmaker, http=http, settings=settings, budget=budget)
        # Set for the second try at the jobs a Workday rate limit held back this run.
        self.second_try = False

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

    async def jobs(self, deadline: float) -> None:
        # Whichever run brought a job in, this pipeline isn't finished with it until it has a
        # score that took its description into account.
        async with self.sessionmaker() as session:
            rows = (
                await session.execute(
                    select(
                        Job.id,
                        func.coalesce(_users(), False),
                        func.coalesce(_rated_rescore(), False),
                    )
                    .where(_unfinished())
                    .order_by(
                        func.coalesce(_users(), False).desc(),
                        func.coalesce(_rated_rescore(), False).desc(),
                        Job.created_at,
                        Job.id,
                    )
                )
            ).all()
            # The same test _process makes before a lookup: a company planned for a web search
            # that never gets a lookup would hold the search back from the others all run. Jobs
            # due only for a 429 retry are left out: their rediscovery may only use a search
            # left over after the planned companies.
            looked_up = {
                job.id: job.company_id
                for job in await session.scalars(
                    select(Job)
                    .options(*JOB_WITH_SOURCES)
                    .where(
                        _unfinished(),
                        Job.ats_job_id.is_(None),
                        or_(and_(Job.fit_score.is_(None), _score_due()), relink_due()),
                    )
                )
                if prefilter(self.prefs, job, internship=internship(job)) is None
            }
        await self.ats.plan_searches(set(looked_up.values()), datetime.now(UTC))
        planned = set(self.ats.search_first)
        # Right after what the user sent, then the rated jobs due a rescore, so the deadline
        # doesn't cut the run before them.
        pending = [
            job_id
            for job_id, *_ in sorted(
                rows, key=lambda r: (not r[1], not r[2], looked_up.get(r[0]) not in planned)
            )
        ]
        for n, job_id in enumerate(pending):
            # A backlog left to run on would hit the worker's timeout before apply and the run
            # record, so what's left waits for the next run.
            if monotonic() > deadline:
                self.counts.deferred = len(pending) - n
                log.info("ingest.budget_spent", deferred=self.counts.deferred)
                break
            await self.job(job_id)
        await self._second_try(deadline)

    async def _second_try(self, deadline: float) -> None:
        # What a short cooldown held back is worth another go now; the rest keeps its rate-limit
        # event, so a later run retries it.
        refused = list(self.ats.refused)
        # Only the ones that recorded the rate limit, which a job past the link window doesn't.
        async with self.sessionmaker() as session:
            due = set(
                await session.scalars(
                    select(Job.id).where(
                        Job.id.in_(refused), rate_limit_retry_due(datetime.now(UTC))
                    )
                )
            )
        self.second_try = True
        for job_id in (j for j in refused if j in due):
            # The wait counts against the budget, which keeps the margin for apply and the record.
            left = deadline - monotonic()
            if left < 0 or not await self.ats.ready_to_retry(max_wait=min(120.0, left)):
                break
            await self.job(job_id)

    async def job(self, job_id: uuid.UUID) -> None:
        # The second try is a job's second turn, not another job.
        self.counts.jobs_considered += not self.second_try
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
            job = await session.get_one(Job, job_id, options=JOB_WITH_SOURCES)
            relink = await session.scalar(select(Job.id).where(Job.id == job_id, relink_due()))
            retry = await session.scalar(
                select(Job.id).where(Job.id == job_id, rate_limit_retry_due(datetime.now(UTC)))
            )
            # Due for more than the retry, so a retry that can't run or finds nothing doesn't end
            # the job's turn.
            due_anyway = await session.scalar(
                select(Job.id).where(Job.id == job_id, or_(_score_due(), relink_due()))
            )
        # A job scored before is back because a description came in, its lookup done, or because
        # the user sent the company's apply page for it, which is worth looking up again.
        previous = job.fit_score
        intern = internship(job)
        # Checked before the ATS lookup as well, so a role ruled out by its title costs no
        # requests; the description the ATS adds can still rule it out afterwards.
        rejection = prefilter(self.prefs, job, internship=intern)
        retrying = retry is not None and relink is None
        # The lookup is rate-limited and retried, so it runs with no transaction open.
        lookup = (
            await self.ats.lookup(job, retry=retrying, again=retrying and self.second_try)
            if rejection is None
            and job.ats_job_id is None
            and (previous is None or relink is not None or retry is not None)
            else None
        )
        # Nothing was asked: Workday isn't accepting requests yet, or this board had its retry.
        skipped = lookup is not None and lookup.skipped
        if skipped and due_anyway is None:
            return
        lookup = None if skipped else lookup

        async with self.sessionmaker() as session, session.begin():
            job = await session.get_one(Job, job_id, options=JOB_WITH_SOURCES, with_for_update=True)
            outcome = Linked.UNMATCHED
            if relink is not None:
                record_event(session, EntityType.JOB, job.id, APPLY_PAGE_CHECKED)
            if lookup is None and retry is not None and rejection is not None:
                # Ruled out, so it has no use for a retry either.
                record_event(session, EntityType.JOB, job.id, ATS_RETRIED)
            if lookup is not None:
                note_rate_limit(session, job, lookup, retried=retry is not None)
                outcome, match = await self.ats.link(session, job, lookup)
                if outcome is Linked.MERGED:
                    self.counts.duplicates_merged += 1
                    return
                if relink is not None and outcome is Linked.LINKED:
                    await move_to_ats(session, job)
                rejection = prefilter(self.prefs, job, internship=intern)
                # The alert's title can leave out what the ATS spells out, like "Senior".
                if rejection is None and match:
                    ats = excluded_title(self.prefs, match.title, internship=intern)
                    rejection = f"ATS {ats}" if ats else None
            # The apply page led nowhere new, and the score already read the description.
            relinked_only = relink is not None and previous is not None and not job.fit_provisional
            if relinked_only and outcome is not Linked.LINKED:
                return
            # Due only for the retry, and it found nothing new: the score stands.
            if (
                retry is not None
                and due_anyway is None
                and rejection is None
                and outcome is not Linked.LINKED
            ):
                return
            if rejection is not None:
                reject_job(session, job, rejection)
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
        provisional = not job.has_description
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
                internship=internship(job),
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
                    Application.practice.is_(False),
                )
            )
            # Only a job with a description, and a score that read it, can be tailored for.
            candidates = await session.scalars(
                select(Job)
                .options(
                    load_only(Job.id, Job.ats_job_id, Job.apply_url),
                    selectinload(Job.sources).load_only(
                        JobSourceRecord.source, JobSourceRecord.url
                    ),
                )
                .where(
                    Job.fit_score >= self.prefs.min_fit_score,
                    Job.fit_provisional.is_(False),
                    described(),
                    Job.closed_at.is_(None),
                    may_auto_apply(now=now, settings=self.settings),
                )
                .order_by(Job.fit_score.desc(), Job.created_at, Job.id)
            )
            # A job only an aggregator links to stays scored and listed, but has nothing to fill
            # until a board poll or ATS lookup finds the company's own listing.
            eligible = [job.id for job in candidates if not needs_company_link(job)]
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
        job = await session.get_one(Job, job_id, options=[selectinload(Job.sources)])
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
                    .where(
                        Application.status == ApplicationStatus.MATCHED,
                        # `teky practice run` tailors its own, one at a time.
                        Application.practice.is_(False),
                    )
                    .order_by(Application.created_at)
                )
            )
        for app_id in matched:
            if await enqueue_tailor(self.queue, app_id):
                self.counts.tailor_enqueued += 1
