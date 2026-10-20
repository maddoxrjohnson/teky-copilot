from collections.abc import AsyncIterator

import httpx
import pytest
import respx
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from sqlalchemy.orm import selectinload

from teky.config import Settings
from teky.db.locks import Lock
from teky.db.models import Application, Company, Event, Job, JobSourceRecord
from teky.domain.applications import ApplicationStatus
from teky.domain.enums import ApplicationChannel, AtsProvider, EntityType, JobSource
from teky.http import PoliteTransport, create_http_client, is_blocked_host
from teky.ingest.fallback import ExtractedJob, ExtractedJobs
from teky.llm.base import LLMError
from teky.llm.fake import FakeLLM, LLMCall
from teky.preferences import DailyCaps, ExcludedKeywords, Preferences
from teky.resume.models import MasterResume, load_master
from teky.services.ingestion import IngestionReport, RunStatus, run_ingestion
from teky.services.scoring import FitScore
from teky.services.workflow import create_application
from tests.fakes import FakeQueue
from tests.ingest.samples import FakeMailbox, load_email, mail
from tests.resume.canned import MASTER

pytestmark = [pytest.mark.db, pytest.mark.respx(assert_all_called=False)]

GREENHOUSE = "https://boards-api.greenhouse.io/v1/boards"
CONTOSO_JOBS = {
    "jobs": [
        {
            "id": 7001,
            "title": "Software Engineer, Platform",
            "location": {"name": "Remote - US"},
            "content": "&lt;p&gt;Build the platform our teams ship on, in Python.&lt;/p&gt;",
            "absolute_url": "https://boards.greenhouse.io/contoso/jobs/7001",
            "updated_at": "2026-10-18T09:00:00-04:00",
        },
        {
            "id": 7002,
            "title": "Product Designer",
            "location": {"name": "Seattle, WA"},
            "content": "&lt;p&gt;Design things.&lt;/p&gt;",
            "absolute_url": "https://boards.greenhouse.io/contoso/jobs/7002",
            "updated_at": "2026-10-18T09:00:00-04:00",
        },
    ]
}
# What the fake fit scorer returns per title; titles left out must never reach the LLM.
SCORES = {
    "Software Engineer, Platform": 0.85,
    "Machine Learning Engineer \u2013 Search": 0.4,
    "Backend Software Engineer (Python)": 0.75,
    "Platform Engineer": 0.9,
}

PREFS = Preferences(
    titles=["Software Engineer", "Backend Engineer", "Platform Engineer"],
    keywords=["Python"],
    excluded_keywords=ExcludedKeywords(
        title=["senior", "staff", "principal"], anywhere=["security clearance", "5+ years"]
    ),
    locations=["New York, NY", "Austin, TX"],
    remote_ok=True,
    min_fit_score=0.6,
    daily_caps=DailyCaps(applications_per_day=10),
    timezone="America/New_York",
)


async def no_sleep(seconds: float) -> None:
    pass


@pytest.fixture
async def http(settings: Settings) -> AsyncIterator[httpx.AsyncClient]:
    fast = settings.model_copy(update={"http_requests_per_second": 1000.0, "http_burst": 100})
    async with create_http_client(fast, sleep=no_sleep) as client:
        yield client


@pytest.fixture(scope="module")
def master() -> MasterResume:
    return load_master(MASTER)


@pytest.fixture
def ats(respx_mock: respx.MockRouter) -> respx.MockRouter:
    respx_mock.get(f"{GREENHOUSE}/contoso").respond(200, json={"name": "Contoso"})
    respx_mock.get(f"{GREENHOUSE}/contoso/jobs").respond(200, json=CONTOSO_JOBS)
    # Unknown companies get an empty 200 from SmartRecruiters rather than a 404.
    respx_mock.get(url__startswith="https://api.smartrecruiters.com/").respond(
        200, json={"totalFound": 0, "content": []}
    )
    respx_mock.route().respond(404)
    return respx_mock


@pytest.fixture
def requested(ats: respx.MockRouter, monkeypatch: pytest.MonkeyPatch) -> list[httpx.URL]:
    # The transport refuses blocked hosts before respx sees them, so record what it was asked for.
    seen: list[httpx.URL] = []
    handle = PoliteTransport.handle_async_request

    async def recording(self: PoliteTransport, request: httpx.Request) -> httpx.Response:
        seen.append(request.url)
        return await handle(self, request)

    monkeypatch.setattr(PoliteTransport, "handle_async_request", recording)
    return seen


def scorer(call: LLMCall) -> FitScore:
    title = call.messages[0]["content"].splitlines()[0].removeprefix("Title: ")
    return FitScore(score=SCORES[title], reasons=[f"scored {title}"])


def scoring_llm(replies: int = 20) -> FakeLLM:
    return FakeLLM({"FitScore": [scorer] * replies})


def alerts() -> FakeMailbox:
    return FakeMailbox(load_email("linkedin"), load_email("indeed"))


async def run(
    committed: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    *,
    llm: FakeLLM,
    queue: FakeQueue,
    settings: Settings,
    master: MasterResume,
    mailbox: FakeMailbox | None = None,
    prefs: Preferences = PREFS,
) -> IngestionReport:
    return await run_ingestion(
        committed,
        mailbox or alerts(),
        http,
        llm=llm,
        queue=queue,
        settings=settings,
        prefs=prefs,
        master=master,
    )


async def applications(committed: async_sessionmaker[AsyncSession]) -> dict[str, Application]:
    async with committed() as session:
        rows = await session.execute(select(Job.title, Application).join(Application))
        return {title: app for title, app in rows}


async def job_titled(committed: async_sessionmaker[AsyncSession], title: str) -> Job:
    async with committed() as session:
        return (
            await session.scalars(
                select(Job).where(Job.title == title).options(selectinload(Job.sources))
            )
        ).one()


async def resolutions(committed: async_sessionmaker[AsyncSession]) -> list[Event]:
    async with committed() as session:
        return list(await session.scalars(select(Event).where(Event.kind == "ats_resolved")))


async def test_alerts_become_matched_applications(
    committed: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    requested: list[httpx.URL],
    settings: Settings,
    master: MasterResume,
) -> None:
    llm, queue = scoring_llm(), FakeQueue()

    report = await run(committed, http, llm=llm, queue=queue, settings=settings, master=master)

    assert report.status is RunStatus.FINISHED
    assert report.errors == []
    counts = report.counts
    assert (counts.emails_listed, counts.postings, counts.jobs_considered) == (2, 6, 6)
    assert (counts.prefiltered, counts.scored, counts.below_min) == (2, 4, 1)
    assert (counts.ats_matched, counts.platform_only) == (1, 3)
    assert (counts.applied, counts.tailor_enqueued) == (3, 3)

    apps = await applications(committed)
    assert {title: (a.status, a.channel) for title, a in apps.items()} == {
        "Software Engineer, Platform": (ApplicationStatus.MATCHED, ApplicationChannel.ATS),
        "Backend Software Engineer (Python)": (
            ApplicationStatus.MATCHED,
            ApplicationChannel.COPILOT,
        ),
        "Platform Engineer": (ApplicationStatus.MATCHED, ApplicationChannel.COPILOT),
    }
    assert queue.jobs == {f"tailor:{a.id}": ("tailor", (str(a.id),)) for a in apps.values()}

    contoso = await job_titled(committed, "Software Engineer, Platform")
    assert (contoso.ats_provider, contoso.ats_job_id) == (AtsProvider.GREENHOUSE, "7001")
    assert contoso.apply_url == "https://boards.greenhouse.io/contoso/jobs/7001"
    assert contoso.description == "Build the platform our teams ship on, in Python."
    assert contoso.fit_score == 0.85
    # The LinkedIn listing stays attached, but it is only ever a record, never fetched.
    assert [s.url for s in contoso.sources] == ["https://www.linkedin.com/jobs/view/4019876543/"]

    async with committed() as session:
        analytics = await session.scalar(select(Company).where(Company.name == "Contoso Analytics"))
    # Contoso's board answers to the "contoso" guess, but it is another company's.
    assert analytics is not None
    assert (analytics.ats_provider, analytics.ats_slug) == (None, None)

    litware = await job_titled(committed, "Platform Engineer")
    assert (litware.ats_job_id, litware.apply_url) == (
        None,
        "https://www.indeed.com/viewjob?jk=9f8e7d6c5b4a3210",
    )

    # Excluded by title, and by location (Denver isn't wanted): no LLM call, no application.
    senior = await job_titled(committed, "Senior Backend Engineer")
    denver = await job_titled(committed, "Junior Data Engineer")
    assert (senior.fit_score, denver.fit_score) == (0.0, 0.0)
    scored_titles = {c.messages[0]["content"].splitlines()[0] for c in llm.calls}
    assert scored_titles == {f"Title: {title}" for title in SCORES}
    assert all(call.model == settings.llm_model_fast for call in llm.calls)

    assert requested
    assert not any(is_blocked_host(url.host) for url in requested)
    # A title the user excluded isn't worth a single request to look up.
    assert not any("northwind" in str(url) for url in requested)

    async with committed() as session:
        run_event = await session.scalar(
            select(Event).where(Event.entity_type == EntityType.INGEST_RUN)
        )
    assert run_event is not None
    assert run_event.entity_id == report.run_id
    assert run_event.payload["counts"]["applied"] == 3


async def test_a_second_run_over_the_same_alerts_changes_nothing(
    committed: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    ats: respx.MockRouter,
    settings: Settings,
    master: MasterResume,
) -> None:
    llm, queue = scoring_llm(), FakeQueue()
    mailbox = alerts()
    await run(
        committed, http, llm=llm, queue=queue, settings=settings, master=master, mailbox=mailbox
    )
    before = (len(llm.calls), len(ats.calls), dict(queue.jobs), await applications(committed))

    again = await run(
        committed, http, llm=llm, queue=queue, settings=settings, master=master, mailbox=mailbox
    )

    counts = again.counts
    assert (counts.emails_already_seen, counts.postings, counts.jobs_considered) == (2, 0, 0)
    assert (counts.applied, counts.tailor_enqueued) == (0, 0)
    after = (len(llm.calls), len(ats.calls), dict(queue.jobs), await applications(committed))
    assert after[:3] == before[:3]
    assert {t: a.id for t, a in after[3].items()} == {t: a.id for t, a in before[3].items()}


async def test_the_daily_cap_keeps_the_best_fits(
    committed: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    ats: respx.MockRouter,
    settings: Settings,
    master: MasterResume,
) -> None:
    capped = PREFS.model_copy(update={"daily_caps": DailyCaps(applications_per_day=2)})
    queue = FakeQueue()

    report = await run(
        committed,
        http,
        llm=scoring_llm(),
        queue=queue,
        settings=settings,
        master=master,
        prefs=capped,
    )

    assert (report.counts.applied, report.counts.over_cap) == (2, 1)
    assert set(await applications(committed)) == {
        "Platform Engineer",
        "Software Engineer, Platform",
    }

    # The cap is per day, so a later run the same day still leaves the third one waiting.
    later = await run(
        committed,
        http,
        llm=scoring_llm(),
        queue=queue,
        settings=settings,
        master=master,
        prefs=capped,
    )
    assert (later.counts.applied, later.counts.over_cap) == (0, 1)


async def test_one_failing_job_does_not_stop_the_others(
    committed: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    ats: respx.MockRouter,
    settings: Settings,
    master: MasterResume,
) -> None:
    def flaky(call: LLMCall) -> FitScore:
        if "Litware" in call.messages[0]["content"]:
            raise LLMError("overloaded")
        return scorer(call)

    llm = FakeLLM({"FitScore": [flaky] * 10})
    mailbox = alerts()

    report = await run(
        committed,
        http,
        llm=llm,
        queue=FakeQueue(),
        settings=settings,
        master=master,
        mailbox=mailbox,
    )

    assert (report.counts.jobs_failed, report.counts.applied) == (1, 2)
    assert len(report.errors) == 1
    assert "LLMError: overloaded" in report.errors[0]
    litware = await job_titled(committed, "Platform Engineer")
    assert litware.fit_score is None
    async with committed() as session:
        failure = await session.scalar(
            select(Event).where(Event.entity_id == litware.id, Event.kind == "ingest_failed")
        )
    assert failure is not None

    retry = await run(
        committed,
        http,
        llm=scoring_llm(),
        queue=FakeQueue(),
        settings=settings,
        master=master,
        mailbox=mailbox,
    )
    assert (retry.counts.jobs_considered, retry.counts.applied) == (1, 1)
    assert "Platform Engineer" in await applications(committed)


async def test_an_ats_listing_seen_under_two_titles_becomes_one_job(
    committed: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    ats: respx.MockRouter,
    settings: Settings,
    master: MasterResume,
) -> None:
    await run(
        committed, http, llm=scoring_llm(), queue=FakeQueue(), settings=settings, master=master
    )
    original = await job_titled(committed, "Software Engineer, Platform")
    # The same role again from Indeed, where a different location string kept it a separate job.
    async with committed() as session, session.begin():
        copy = Job(
            company_id=original.company_id,
            title="Software Engineer, Platform",
            location="Remote - US",
            apply_url="https://www.indeed.com/viewjob?jk=00000000000000a1",
            dedupe_key="copy",
        )
        session.add(copy)
        await session.flush()
        session.add(
            JobSourceRecord(
                job_id=copy.id,
                source=JobSource.INDEED,
                external_id="00000000000000a1",
                url="https://www.indeed.com/viewjob?jk=00000000000000a1",
            )
        )
        copy_id = copy.id

    report = await run(
        committed, http, llm=scoring_llm(), queue=FakeQueue(), settings=settings, master=master
    )

    assert report.counts.duplicates_merged == 1
    async with committed() as session:
        assert await session.get(Job, copy_id) is None
        moved = await session.scalars(
            select(JobSourceRecord.external_id).where(JobSourceRecord.job_id == original.id)
        )
        assert set(moved) == {"4019876543", "00000000000000a1"}
    merged = [e for e in await resolutions(committed) if e.payload["outcome"] == "merged"]
    assert [e.entity_id for e in merged] == [original.id]


async def test_a_duplicate_that_has_an_application_is_kept_apart(
    committed: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    ats: respx.MockRouter,
    settings: Settings,
    master: MasterResume,
) -> None:
    await run(
        committed, http, llm=scoring_llm(), queue=FakeQueue(), settings=settings, master=master
    )
    original = await job_titled(committed, "Software Engineer, Platform")
    async with committed() as session, session.begin():
        copy = Job(
            company_id=original.company_id,
            title="Software Engineer, Platform",
            location="Remote - US",
            apply_url="https://www.indeed.com/viewjob?jk=00000000000000a1",
            dedupe_key="copy",
        )
        session.add(copy)
        await session.flush()
        await create_application(session, copy, ApplicationChannel.COPILOT)
        copy_id = copy.id

    report = await run(
        committed, http, llm=scoring_llm(), queue=FakeQueue(), settings=settings, master=master
    )

    assert report.errors == []
    assert report.counts.duplicates_merged == 0
    async with committed() as session:
        kept = await session.get_one(Job, copy_id)
    assert (kept.ats_job_id, kept.fit_score) == (None, 0.85)
    (event,) = [e for e in await resolutions(committed) if e.entity_id == copy_id]
    assert event.payload["outcome"] == "kept_apart"
    assert event.payload["duplicate_of"] == str(original.id)


async def test_an_ats_title_the_user_excluded_rules_the_job_out(
    committed: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    ats: respx.MockRouter,
    settings: Settings,
    master: MasterResume,
) -> None:
    listing = CONTOSO_JOBS["jobs"][0] | {"title": "Software Engineer II, Platform"}
    ats.get(f"{GREENHOUSE}/contoso/jobs").respond(200, json={"jobs": [listing]})
    title = PREFS.excluded_keywords.model_copy(update={"title": ["ii"]})
    prefs = PREFS.model_copy(update={"excluded_keywords": title})
    llm = scoring_llm()

    await run(
        committed, http, llm=llm, queue=FakeQueue(), settings=settings, master=master, prefs=prefs
    )

    contoso = await job_titled(committed, "Software Engineer, Platform")
    assert (contoso.ats_job_id, contoso.fit_score) == ("7001", 0.0)
    assert "Software Engineer, Platform" not in await applications(committed)
    assert all("Software Engineer, Platform" not in c.messages[0]["content"] for c in llm.calls)


async def test_a_posting_the_llm_read_needs_an_exact_ats_match(
    committed: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    ats: respx.MockRouter,
    settings: Settings,
    master: MasterResume,
) -> None:
    unreadable = mail(
        "jobalerts-noreply@linkedin.com", "Software Engineer: new jobs", "<p>New jobs for you</p>"
    )
    guessed = ExtractedJob(
        title="Software Engineer, Platform", company="Contoso", location="Remote - US"
    )
    llm = scoring_llm()
    llm.add(ExtractedJobs, ExtractedJobs(jobs=[guessed]))

    await run(
        committed,
        http,
        llm=llm,
        queue=FakeQueue(),
        settings=settings,
        master=master,
        mailbox=FakeMailbox(unreadable),
    )

    job = await job_titled(committed, "Software Engineer, Platform")
    assert job.sources[0].raw["confidence"] == "low"
    assert job.ats_job_id is None
    (event,) = await resolutions(committed)
    assert event.payload["outcome"] == "unmatched"
    async with committed() as session:
        app = await session.scalar(select(Application).where(Application.job_id == job.id))
    assert app is not None
    assert app.channel is ApplicationChannel.COPILOT


async def test_a_run_already_in_progress_is_skipped(
    committed: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    ats: respx.MockRouter,
    settings: Settings,
    master: MasterResume,
) -> None:
    llm = scoring_llm()
    engine: AsyncEngine = committed.kw["bind"]
    async with engine.connect() as conn:
        await conn.execute(select(func.pg_advisory_lock(Lock.INGEST_RUN)))
        try:
            report = await run(
                committed, http, llm=llm, queue=FakeQueue(), settings=settings, master=master
            )
        finally:
            await conn.execute(select(func.pg_advisory_unlock(Lock.INGEST_RUN)))

    assert report.status is RunStatus.SKIPPED
    assert llm.calls == []
    async with committed() as session:
        assert await session.scalar(select(func.count()).select_from(Company)) == 0
