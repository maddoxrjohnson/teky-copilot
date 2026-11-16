from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta

import httpx
import pytest
import respx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from teky.config import Settings
from teky.db.models import Application, Job
from teky.domain.applications import ApplicationOutcome, ApplicationStatus
from teky.domain.enums import ApplicationChannel
from teky.http import create_http_client
from teky.llm.fake import FakeLLM
from teky.resume.models import load_master
from teky.services.ingestion import run_ingestion
from teky.services.workflow import create_application
from tests.factories import DESCRIPTION, events_for, make_application, make_job
from tests.fakes import FakeQueue
from tests.ingest.samples import FakeMailbox
from tests.resume.canned import MASTER
from tests.services.test_ingestion import PREFS, no_sleep

pytestmark = [pytest.mark.db, pytest.mark.respx(assert_all_called=False)]

S = ApplicationStatus


@pytest.mark.parametrize("finished", [S.SUBMITTED, S.REJECTED, S.FAILED])
async def test_a_job_can_be_applied_to_again_once_the_last_one_finished(
    db: AsyncSession, finished: ApplicationStatus
) -> None:
    first = await make_application(db, status=finished)
    job = await db.get_one(Job, first.job_id)

    again = await create_application(db, job, ApplicationChannel.ATS)

    assert again is not None
    assert again.id != first.id


@pytest.mark.parametrize("on_its_way", [S.DISCOVERED, S.PENDING_REVIEW, S.NEEDS_HUMAN])
async def test_only_one_application_per_job_is_on_its_way(
    db: AsyncSession, on_its_way: ApplicationStatus
) -> None:
    first = await make_application(db, status=on_its_way)
    job = await db.get_one(Job, first.job_id)

    assert await create_application(db, job, ApplicationChannel.ATS) is None


@pytest.mark.parametrize("on_its_way", [S.DISCOVERED, S.TAILORED, S.PENDING_REVIEW])
async def test_a_real_application_takes_over_from_a_practice_run(
    db: AsyncSession, on_its_way: ApplicationStatus
) -> None:
    practice = await make_application(db, status=on_its_way, practice=True)
    job = await db.get_one(Job, practice.job_id)

    real = await create_application(db, job, ApplicationChannel.ATS)

    assert real is not None
    assert not real.practice
    await db.refresh(practice)
    assert practice.status is S.WITHDRAWN
    assert "replaced_by_real" in [e.kind for e in await events_for(db, practice.id)]


async def test_a_practice_run_never_replaces_another(db: AsyncSession) -> None:
    running = await make_application(db, status=S.TAILORED, practice=True)
    job = await db.get_one(Job, running.job_id)

    assert await create_application(db, job, ApplicationChannel.ATS, practice=True) is None
    await db.refresh(running)
    assert running.status is S.TAILORED


@pytest.fixture
async def http(settings: Settings) -> AsyncIterator[httpx.AsyncClient]:
    fast = settings.model_copy(update={"http_requests_per_second": 1000.0, "http_burst": 100})
    async with create_http_client(fast, sleep=no_sleep) as client:
        yield client


@pytest.fixture(autouse=True)
def offline(respx_mock: respx.MockRouter) -> None:
    respx_mock.route().respond(404)


NOW = datetime.now(UTC)


async def reposted(
    committed: async_sessionmaker[AsyncSession],
    status: ApplicationStatus,
    *,
    days_ago: int,
    outcome: ApplicationOutcome = ApplicationOutcome.NONE,
    same_posting: bool = False,
    practice: bool = False,
) -> Job:
    """A role applied to before, now open again under a new posting that fits well."""
    async with committed() as session, session.begin():
        old = await make_job(session, "Platform Engineer", company="Fabrikam", closed=True)
        new = await make_job(
            session, "Platform Engineer", company="Fabrikam", fit_score=0.9, description=DESCRIPTION
        )
        new.role_key = old.role_key
        app = await make_application(
            session, new if same_posting else old, status, practice=practice
        )
        at = NOW - timedelta(days=days_ago)
        if status in (S.SUBMITTED, S.WITHDRAWN):
            app.submitted_at = app.applied_at = at
        app.outcome = outcome
        app.updated_at = at
        await session.flush()
        return new


async def applied_to(
    committed: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    settings: Settings,
    job: Job,
) -> bool:
    report = await run_ingestion(
        committed,
        FakeMailbox(),
        http,
        llm=FakeLLM(),
        queue=FakeQueue(),
        settings=settings,
        prefs=PREFS,
        master=load_master(MASTER),
    )
    async with committed() as session:
        made = await session.scalar(select(Application.id).where(Application.job_id == job.id))
    assert report.counts.applied == int(made is not None)
    return made is not None


@pytest.mark.parametrize(
    ("history", "expected"),
    [
        # Still on its way for the earlier posting.
        ((S.PENDING_REVIEW, 1, ApplicationOutcome.NONE), False),
        ((S.NEEDS_HUMAN, 200, ApplicationOutcome.NONE), False),
        # Submitted recently, whatever came of it.
        ((S.SUBMITTED, 10, ApplicationOutcome.NONE), False),
        ((S.SUBMITTED, 10, ApplicationOutcome.REJECTED), False),
        ((S.SUBMITTED, 60, ApplicationOutcome.INTERVIEW), False),
        # Turned down by the company a while ago, or long enough ago that it's worth another go.
        ((S.SUBMITTED, 40, ApplicationOutcome.REJECTED), True),
        ((S.SUBMITTED, 100, ApplicationOutcome.NONE), True),
        # Withdrawn by the user: nothing to wait for, however recent.
        ((S.WITHDRAWN, 100, ApplicationOutcome.NONE), True),
        ((S.WITHDRAWN, 3, ApplicationOutcome.NONE), True),
        # Turned down by the user in review: not straight back, but not never.
        ((S.REJECTED, 10, ApplicationOutcome.NONE), False),
        ((S.REJECTED, 100, ApplicationOutcome.NONE), True),
        # Teky failed to get it in; that says nothing about the role.
        ((S.FAILED, 1, ApplicationOutcome.NONE), True),
    ],
)
async def test_teky_applies_to_a_role_again_only_when_it_makes_sense(
    committed: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    settings: Settings,
    history: tuple[ApplicationStatus, int, ApplicationOutcome],
    expected: bool,
) -> None:
    status, days_ago, outcome = history
    job = await reposted(committed, status, days_ago=days_ago, outcome=outcome)
    assert await applied_to(committed, http, settings, job) is expected


async def test_the_same_posting_is_never_applied_to_twice_by_teky(
    committed: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    settings: Settings,
) -> None:
    job = await reposted(committed, S.SUBMITTED, days_ago=365, same_posting=True)
    async with committed() as session:
        before = await session.scalar(select(Application.id).where(Application.job_id == job.id))

    await run_ingestion(
        committed,
        FakeMailbox(),
        http,
        llm=FakeLLM(),
        queue=FakeQueue(),
        settings=settings,
        prefs=PREFS,
        master=load_master(MASTER),
    )

    async with committed() as session:
        apps = list(
            await session.scalars(select(Application.id).where(Application.job_id == job.id))
        )
    assert apps == [before]


async def test_a_withdrawn_application_frees_its_own_posting_too(
    committed: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    settings: Settings,
) -> None:
    job = await reposted(committed, S.WITHDRAWN, days_ago=3, same_posting=True)

    await run_ingestion(
        committed,
        FakeMailbox(),
        http,
        llm=FakeLLM(),
        queue=FakeQueue(),
        settings=settings,
        prefs=PREFS,
        master=load_master(MASTER),
    )

    async with committed() as session:
        statuses = list(
            await session.scalars(select(Application.status).where(Application.job_id == job.id))
        )
    assert len(statuses) == 2
    assert S.WITHDRAWN in statuses


@pytest.mark.parametrize("same_posting", [False, True])
async def test_a_practice_run_never_holds_teky_back(
    committed: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    settings: Settings,
    same_posting: bool,
) -> None:
    job = await reposted(
        committed, S.PENDING_REVIEW, days_ago=1, same_posting=same_posting, practice=True
    )
    assert await applied_to(committed, http, settings, job)


async def test_the_waits_come_from_the_settings(
    committed: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    settings: Settings,
) -> None:
    job = await reposted(committed, S.SUBMITTED, days_ago=10)
    eager = settings.model_copy(update={"reapply_after_days": 7})
    assert await applied_to(committed, http, eager, job)
