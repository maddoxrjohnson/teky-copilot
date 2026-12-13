"""Practice runs: dry-run fills of real job forms, spread over many form systems and
companies, to find where filling breaks."""

import hashlib
import uuid
from collections import defaultdict, deque
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from urllib.parse import urlsplit

import structlog
from pydantic import BaseModel, Field
from sqlalchemy import ColumnElement, and_, exists, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import selectinload

from teky.apply.adapters.workday_sign_in import tenant_key
from teky.ats.discovery.detection import ats_board
from teky.db.models import Application, Company, Event, Job, JobSourceRecord, in_flight
from teky.domain.applications import ApplicationStatus
from teky.domain.enums import ApplicationChannel, AtsProvider, EntityType, JobSource
from teky.domain.jobs import JobPosting, same_url
from teky.http import is_blocked_host, is_workday_host
from teky.services.descriptions import described
from teky.services.events import record_event
from teky.services.jobs import find_job, upsert_job_from_source
from teky.services.workflow import (
    company_page,
    create_application,
    fills_in_chrome_only,
    has_form_link,
    transition_application,
)

log = structlog.get_logger()

PER_HOST_PER_HOUR = 4
# 12-05: eight Workday picks from one IP in ~20 min got Turnstile challenges and HTTP 429s.
WORKDAY_PER_HOUR = 2
# Refills of the same application a day, to confirm fixes, on top of its first fill.
RECHECKS_PER_DAY = 2
FILLS = ("form_prepared", "prepare_failed")
# One re-prepare per application per commit, past the day limits, to check a fix just shipped.
AFTER_FIX = "practice_after_fix"
# Left by a pick alone, or a run cut short before its prepare.
WAITING = (ApplicationStatus.MATCHED, ApplicationStatus.TAILORED)
# Jobs `teky practice ingest` found with Quinn-type queries (experienced roles of another
# kind at enterprise ATSs), still filled as Maddox. About this share of picks come from them,
# counted over the last SHARE_DAYS so one-at-a-time runs still reach it.
QUINN_POOL = "quinn"
QUINN_SHARE = 0.3
SHARE_DAYS = 7
# Recorded on each pick, since a job's tag follows whichever query saw it last.
POOL_PICKED = "practice_pool"


class NotPractice(Exception):
    def __init__(self, ids: Iterable[uuid.UUID]) -> None:
        listed = ", ".join(str(i) for i in ids)
        super().__init__(f"not practice applications: {listed}")


@dataclass(frozen=True, slots=True)
class Pick:
    application_id: uuid.UUID
    company: str
    ats: str
    host: str
    # Started earlier and left waiting, rather than picked now.
    resumed: bool = False
    pool: str = "maddox"


@dataclass(frozen=True, slots=True)
class Picked:
    picks: list[Pick]
    # Open jobs with no company or ATS link to fill, so nothing to practise on.
    link_misses: int
    # Open jobs on a system Teky never fills, left out so they don't use up picks.
    unfillable: int = 0
    # Open jobs with no description, left out when there's no uploaded resume PDF to send
    # instead of a tailored one.
    undescribed: int = 0


@dataclass(frozen=True, slots=True)
class Ran:
    application_id: uuid.UUID
    ats: str
    status: ApplicationStatus | None
    reason: str | None


@dataclass(frozen=True, slots=True)
class _Candidate:
    job_id: uuid.UUID
    company_id: uuid.UUID
    company: str
    ats: str
    host: str
    group: tuple[str, str]
    pool: str


def in_quinn_pool() -> ColumnElement[bool]:
    """Whether the job (in the enclosing query) came in from a Quinn-type practice query."""
    return exists().where(
        JobSourceRecord.job_id == Job.id,
        JobSourceRecord.raw["practice_pool"].astext == QUINN_POOL,
    )


def picked_quinn() -> ColumnElement[bool]:
    """Whether the application (in the enclosing query) was picked from the Quinn-type pool."""
    return exists().where(
        Event.entity_type == EntityType.APPLICATION,
        Event.entity_id == Application.id,
        Event.kind == POOL_PICKED,
        Event.payload["pool"].astext == QUINN_POOL,
    )


def _pool(quinn: bool) -> str:
    return QUINN_POOL if quinn else "maddox"


def _host(url: str) -> str:
    return (urlsplit(url).hostname or "").lower()


def fillable(job: Job) -> bool:
    """Whether Teky has a company or ATS link to fill, rather than a board or an email."""
    host = _host(job.apply_url)
    return has_form_link(job) and bool(host) and not is_blocked_host(host)


# Systems whose practice runs never reach a form. Oracle HCM and SuccessFactors showed no form or
# wanted a login, and SmartRecruiters always answered with a DataDome CAPTCHA; only Oracle has
# an adapter. iCIMS has one, but it stops before Apply on purpose (robots.txt keeps clients out of
# its sign-in), and Taleo's stops at its sign-in because Teky makes no Taleo accounts yet. A
# company site with no known system still goes to the generic adapter.
UNFILLABLE = frozenset(
    {
        AtsProvider.ICIMS,
        AtsProvider.ORACLE,
        AtsProvider.SMARTRECRUITERS,
        AtsProvider.SUCCESSFACTORS,
        AtsProvider.TALEO,
    }
)


def _ats(provider: AtsProvider | None) -> str:
    return provider.value if provider else "unknown"


def _group(provider: AtsProvider | None, url: str) -> tuple[str, str]:
    # Workday tenants sharing a myworkdaysite.com host are different companies' forms; any
    # other URL's tenant is its host. A Workday link with no ATS linked yet still gets the
    # Workday adapter, which goes by the host.
    ats = AtsProvider.WORKDAY.value if is_workday_host(_host(url)) else _ats(provider)
    return (ats, tenant_key(url))


class _WorkdayCap:
    """Workday picks and fills in the last hour: at most WORKDAY_PER_HOUR, and one per tenant.
    The harness runs each application as its own `--n 1` process, so this comes from the
    database rather than one pick() call."""

    def __init__(self, now: datetime) -> None:
        self.now = now
        # (application, tenant, when, filled)
        self.marks: list[tuple[uuid.UUID, str, datetime, bool]] = []

    def add(self, app_id: uuid.UUID, group: tuple[str, str], when: datetime, filled: bool) -> None:
        if group[0] == AtsProvider.WORKDAY.value:
            self.marks.append((app_id, group[1], when, filled))

    def blocks(self, group: tuple[str, str], *, own: uuid.UUID | None = None) -> bool:
        if group[0] != AtsProvider.WORKDAY.value:
            return False
        hour = self.now - timedelta(hours=1)
        # As with the host limit, an application's own unfilled pick is the place it will use.
        marks = [m for m in self.marks if m[2] >= hour and (m[3] or m[0] != own)]
        return len({m[0] for m in marks}) >= WORKDAY_PER_HOUR or group[1] in {m[1] for m in marks}

    def take(self, app_id: uuid.UUID, group: tuple[str, str]) -> None:
        self.marks = [m for m in self.marks if m[3] or m[0] != app_id]
        self.add(app_id, group, self.now, True)


class _Limits:
    """Practice activity in the windows the limits look at. A fill (prepared or failed) counts
    each time it happens; a pick that hasn't been filled yet holds its place until it is."""

    def __init__(self, now: datetime) -> None:
        self.now = now
        # (application, company, host, when, filled)
        self.marks: list[tuple[uuid.UUID, uuid.UUID, str, datetime, bool]] = []
        self.workday = _WorkdayCap(now)

    def allows(self, company_id: uuid.UUID, host: str, *, own: uuid.UUID | None = None) -> bool:
        day = self.now - timedelta(days=1)
        # An application's own unfilled pick is the place it is about to use.
        marks = [m for m in self.marks if m[4] or m[0] != own]
        recheck = sum(1 for m in marks if m[0] == own and m[3] >= day) <= RECHECKS_PER_DAY
        others = [m for m in marks if not (recheck and m[0] == own)]
        if any(m[1] == company_id and m[3] >= day for m in others):
            return False
        return self.host_allows(host, own=own)

    def host_allows(self, host: str, *, own: uuid.UUID | None = None) -> bool:
        hour = self.now - timedelta(hours=1)
        marks = [m for m in self.marks if m[4] or m[0] != own]
        return sum(1 for m in marks if m[2] == host and m[3] >= hour) < PER_HOST_PER_HOUR

    def pick(self, app_id: uuid.UUID, company_id: uuid.UUID, host: str) -> None:
        self.marks.append((app_id, company_id, host, self.now, False))

    def fill(self, app_id: uuid.UUID, company_id: uuid.UUID, host: str) -> None:
        self.marks = [m for m in self.marks if m[4] or m[0] != app_id]
        self.marks.append((app_id, company_id, host, self.now, True))


async def _limits(session: AsyncSession, now: datetime) -> _Limits:
    limits = _Limits(now)
    since = now - timedelta(days=1)
    rows = await session.execute(
        select(
            Application.id,
            Job.company_id,
            Job.ats_provider,
            Job.apply_url,
            Application.created_at,
            Event.created_at,
        )
        .join(Job, Job.id == Application.job_id)
        .outerjoin(
            Event,
            and_(
                Event.entity_type == EntityType.APPLICATION,
                Event.entity_id == Application.id,
                Event.kind.in_(FILLS),
                Event.created_at >= since,
            ),
        )
        .where(
            Application.practice.is_(True),
            or_(Application.created_at >= since, Event.id.is_not(None)),
        )
    )
    for app_id, company_id, provider, url, created_at, filled_at in rows:
        filled = filled_at is not None
        when = filled_at if filled_at is not None else created_at
        limits.marks.append((app_id, company_id, _host(url), when, filled))
        limits.workday.add(app_id, _group(provider, url), when, filled)
    return limits


async def pick(
    session: AsyncSession,
    n: int,
    *,
    now: datetime,
    resume: bool = False,
    uploaded_pdf: bool = True,
) -> Picked:
    """Start up to n practice applications, one job per (ATS, host) group in turn, groups
    never practised on first. With `resume`, practice runs left waiting (from a pick alone or
    a run cut short) are taken first, so none stays in flight for good."""
    limits = await _limits(session, now)
    picks: list[Pick] = []
    workday = limits.workday
    if resume:
        picks = await _waiting(session, n, limits, uploaded_pdf=uploaded_pdf)

    tried: set[tuple[str, str]] = set()
    last_tried: dict[tuple[str, str], datetime] = {}
    past = await session.execute(
        select(Job.apply_url, Job.ats_provider, Application.created_at)
        .join(Job, Job.id == Application.job_id)
        .where(Application.practice.is_(True))
    )
    for url, provider, created_at in past:
        group = _group(provider, url)
        tried.add(group)
        last_tried[group] = max(created_at, last_tried.get(group, created_at))

    rows = await session.execute(
        select(Job, Company.name, in_quinn_pool())
        .options(selectinload(Job.sources))
        .join(Company, Company.id == Job.company_id)
        .where(
            Job.closed_at.is_(None),
            ~exists().where(Application.job_id == Job.id, in_flight()),
        )
        .order_by(Job.created_at.desc(), Job.id)
    )
    pools: dict[str, dict[tuple[str, str], deque[_Candidate]]] = defaultdict(
        lambda: defaultdict(deque)
    )
    link_misses = unfillable = undescribed = 0
    for job, company, quinn in rows:
        if not fillable(job):
            link_misses += 1
            continue
        if job.ats_provider in UNFILLABLE or fills_in_chrome_only(job.apply_url):
            unfillable += 1
            continue
        if not uploaded_pdf and not job.has_description:
            undescribed += 1
            continue
        host = _host(job.apply_url)
        group = _group(job.ats_provider, job.apply_url)
        pool = _pool(quinn)
        pools[pool][group].append(
            _Candidate(job.id, job.company_id, company, _ats(job.ats_provider), host, group, pool)
        )

    async def take(pool: str, upto: int) -> None:
        groups = pools[pool]
        order = sorted(groups, key=lambda g: (g in tried, last_tried.get(g, now), g))
        while len(picks) < upto and order:
            for group in list(order):
                if len(picks) >= upto:
                    break
                # Checked first, so a capped Workday group pops no candidates.
                candidate = None if workday.blocks(group) else _next_allowed(groups[group], limits)
                if candidate is None:
                    order.remove(group)
                    continue
                job = await session.get_one(Job, candidate.job_id)
                app = await create_application(session, job, ApplicationChannel.ATS, practice=True)
                if app is None:
                    continue
                await transition_application(
                    session, app, ApplicationStatus.MATCHED, reason="practice run", actor="practice"
                )
                record_event(session, EntityType.APPLICATION, app.id, POOL_PICKED, {"pool": pool})
                limits.pick(app.id, candidate.company_id, candidate.host)
                workday.take(app.id, group)
                picks.append(
                    Pick(app.id, candidate.company, candidate.ats, candidate.host, pool=pool)
                )

    # The Quinn-type share first, then Maddox-type jobs, then more Quinn-type ones if those ran out.
    await take(QUINN_POOL, len(picks) + await _quinn_quota(session, n - len(picks), now=now))
    await take("maddox", n)
    await take(QUINN_POOL, n)
    return Picked(picks, link_misses, unfillable, undescribed)


async def _quinn_quota(session: AsyncSession, fresh: int, *, now: datetime) -> int:
    total, quinn = (
        await session.execute(
            select(func.count(), func.count().filter(picked_quinn()))
            .select_from(Application)
            .where(
                Application.practice.is_(True),
                Application.created_at >= now - timedelta(days=SHARE_DAYS),
            )
        )
    ).one()
    # Rounded half up, so a lone pick after a lone Maddox-type one is Quinn-type.
    due = int(QUINN_SHARE * (total + fresh) + 0.5) - quinn
    return max(0, min(due, fresh))


async def _waiting(
    session: AsyncSession, n: int, limits: _Limits, *, uploaded_pdf: bool
) -> list[Pick]:
    rows = await session.execute(
        select(
            Application.id,
            Job.company_id,
            Company.name,
            Job.ats_provider,
            Job.apply_url,
            described(),
            picked_quinn(),
        )
        .join(Job, Job.id == Application.job_id)
        .join(Company, Company.id == Job.company_id)
        .where(Application.practice.is_(True), Application.status.in_(WAITING))
        .order_by(Application.created_at, Application.id)
    )
    picks: list[Pick] = []
    for app_id, company_id, company, provider, url, has_description, quinn in rows:
        if len(picks) >= n:
            break
        # It would wait for an upload again, taking every pick of the run.
        if not uploaded_pdf and not has_description:
            continue
        group = _group(provider, url)
        if limits.workday.blocks(group, own=app_id):
            continue
        host = _host(url)
        if not limits.allows(company_id, host, own=app_id):
            continue
        limits.fill(app_id, company_id, host)
        limits.workday.take(app_id, group)
        picks.append(Pick(app_id, company, _ats(provider), host, resumed=True, pool=_pool(quinn)))
    return picks


def _next_allowed(queue: deque[_Candidate], limits: _Limits) -> _Candidate | None:
    while queue:
        candidate = queue.popleft()
        if limits.allows(candidate.company_id, candidate.host):
            return candidate
    return None


Step = Callable[[uuid.UUID], Awaitable[object]]


async def run(
    sessionmaker: async_sessionmaker[AsyncSession],
    application_ids: Iterable[uuid.UUID],
    *,
    tailor: Step,
    attach: Step,
    prepare: Step,
) -> list[Ran]:
    """Give each practice application a resume and fill its form, one at a time."""
    results = []
    for app_id in application_ids:
        try:
            async with sessionmaker() as session:
                app = await session.get_one(Application, app_id)
                job = await session.get_one(Job, app.job_id)
                described, status = job.has_description, app.status
            # A job with no description still has a form worth practising on, so it gets the
            # master PDF rather than waiting for a description like a real application would.
            if status is not ApplicationStatus.TAILORED:
                await (tailor if described else attach)(app_id)
            if await _status(sessionmaker, app_id) is ApplicationStatus.TAILORED:
                await prepare(app_id)
        except Exception:
            log.exception("practice.run_crashed", application_id=str(app_id))
        results.append(await _result(sessionmaker, app_id))
    return results


async def prepare_again(
    sessionmaker: async_sessionmaker[AsyncSession],
    application_ids: list[uuid.UUID],
    *,
    prepare: Step,
    now: datetime,
    after_fix: str | None = None,
) -> tuple[list[Ran], list[uuid.UUID]]:
    """Prepare practice applications again, one at a time. Those that would break a limit
    are left out and returned second, to try later. With `after_fix` (the commit a fix
    shipped in), each one not yet rechecked at that commit skips the day limits."""
    async with sessionmaker() as session, session.begin():
        rows = await session.execute(
            select(Application.id, Job.company_id, Job.apply_url)
            .join(Job, Job.id == Application.job_id)
            .where(Application.id.in_(application_ids), Application.practice.is_(True))
        )
        places = {app_id: (company_id, _host(url)) for app_id, company_id, url in rows}
        limits = await _limits(session, now)
        if refused := [i for i in application_ids if i not in places]:
            raise NotPractice(refused)
        rechecked = set()
        if after_fix is not None:
            rechecked = set(
                await session.scalars(
                    select(Event.entity_id).where(
                        Event.entity_type == EntityType.APPLICATION,
                        Event.entity_id.in_(application_ids),
                        Event.kind == AFTER_FIX,
                        Event.payload["sha"].astext == after_fix,
                    )
                )
            )
        allowed, over = [], []
        for app_id in application_ids:
            company_id, host = places[app_id]
            if after_fix is not None and app_id not in rechecked:
                ok = limits.host_allows(host, own=app_id)
                if ok:
                    # Recorded before the prepare, so a crashed recheck still uses its turn.
                    record_event(
                        session, EntityType.APPLICATION, app_id, AFTER_FIX, {"sha": after_fix}
                    )
                    rechecked.add(app_id)
            else:
                ok = limits.allows(company_id, host, own=app_id)
            if ok:
                limits.fill(app_id, company_id, host)
                allowed.append(app_id)
            else:
                over.append(app_id)
    results = []
    for app_id in allowed:
        try:
            await prepare(app_id)
        except Exception:
            log.exception("practice.prepare_crashed", application_id=str(app_id))
        results.append(await _result(sessionmaker, app_id))
    return results, over


async def _status(
    sessionmaker: async_sessionmaker[AsyncSession], app_id: uuid.UUID
) -> ApplicationStatus:
    async with sessionmaker() as session:
        return (await session.get_one(Application, app_id)).status


async def _result(sessionmaker: async_sessionmaker[AsyncSession], app_id: uuid.UUID) -> Ran:
    async with sessionmaker() as session:
        row = (
            await session.execute(
                select(Application.status, Application.failure_reason, Job.ats_provider)
                .join(Job, Job.id == Application.job_id)
                .where(Application.id == app_id)
            )
        ).one_or_none()
    if row is None:
        return Ran(app_id, "unknown", None, "no such application")
    status, reason, provider = row
    return Ran(app_id, _ats(provider), status, reason)


class SeedEntry(BaseModel):
    """A job a hosted Teky's real application got stuck on, as `practice report --real --json`
    lists it."""

    apply_url: str = Field(min_length=1)
    company: str = Field(min_length=1)
    title: str = Field(min_length=1)
    # Part of the key that tells one job from another, so same-titled jobs elsewhere stay apart.
    location: str | None = None
    hosted_app_id: uuid.UUID | None = None
    closed: bool = False


@dataclass(frozen=True, slots=True)
class Seeded:
    seeded: int
    existing: int
    # Taken for a job already there under another link, so that link isn't practised on.
    merged: int
    closed: int
    # Hosts only: a board's link can carry the person's own search or tracking ids.
    unfillable: list[str]


def _plain_host(url: str) -> bool:
    # A browser may read a host with these differently from urlsplit, past the blocked-host check.
    netloc = urlsplit(url).netloc
    return netloc.isascii() and not any(c in netloc for c in "\\%@")


async def seed(
    session: AsyncSession, entries: Iterable[SeedEntry], *, persona: str | None = None
) -> Seeded:
    """Add the jobs as Teky's own, for a harness whose jobs come only from someone else's stuck
    applications. Nothing here fetches a page: the link is checked by its host alone."""
    seeded = existing = merged = closed = 0
    unfillable: list[str] = []
    for entry in entries:
        if entry.closed:
            closed += 1
            continue
        if not (_plain_host(entry.apply_url) and company_page(entry.apply_url)):
            unfillable.append(_host(entry.apply_url) or "(no host)")
            continue
        board = ats_board(entry.apply_url)
        raw: dict[str, str] = {"via": "practice_seed"}
        if entry.hosted_app_id is not None:
            raw["hosted_app_id"] = str(entry.hosted_app_id)
        if persona == QUINN_POOL:
            raw["practice_pool"] = QUINN_POOL
        posting = JobPosting(
            company_name=entry.company,
            title=entry.title,
            apply_url=entry.apply_url,
            source=JobSource.MANUAL,
            external_id=f"seed-{hashlib.sha256(entry.apply_url.encode()).hexdigest()[:40]}",
            url=entry.apply_url,
            location=entry.location,
            ats_provider=board[0] if board else None,
            raw=raw,
        )
        known = await find_job(session, posting)
        job = await upsert_job_from_source(session, posting)
        if not same_url(job.apply_url, entry.apply_url):
            merged += 1
        elif known is None or known.id != job.id:
            seeded += 1
        else:
            existing += 1
    return Seeded(seeded, existing, merged, closed, unfillable)
