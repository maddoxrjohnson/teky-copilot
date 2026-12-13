import asyncio
import json
import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
from pydantic import SecretStr
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from sqlalchemy.orm import selectinload

from teky.config import Settings
from teky.db.locks import Lock
from teky.db.models import (
    Application,
    Company,
    CopilotPairing,
    Event,
    IngestedEmail,
    Job,
    JobSourceRecord,
)
from teky.domain.applications import ApplicationStatus
from teky.domain.enums import (
    ApplicationChannel,
    AtsProvider,
    DescriptionSource,
    EntityType,
    JobSource,
    RatingSource,
    RatingVerdict,
)
from teky.http import PoliteTransport, WorkdayPacer, create_http_client, is_blocked_host
from teky.ingest.fallback import ExtractedJob, ExtractedJobs
from teky.llm.base import LLMError
from teky.llm.fake import FakeLLM, LLMCall
from teky.network.brave import BRAVE_URL
from teky.preferences import DailyCaps, Discovery, ExcludedKeywords, Preferences
from teky.resume.models import MasterResume, load_master
from teky.services.ats_linking import AtsLinker
from teky.services.copilot import create_pairing
from teky.services.descriptions import set_description, shelve
from teky.services.events import record_event
from teky.services.ingestion import (
    MAX_SCORE_ATTEMPTS,
    IngestionReport,
    RunStatus,
    reprefilter,
    rescore_described,
    run_ingestion,
)
from teky.services.jobs import upsert_job_from_source
from teky.services.listings import ATS_RATE_LIMITED, ApplyKind, Listing, send_listing
from teky.services.ratings import save_rating
from teky.services.scoring import FitScore
from teky.services.workflow import create_application, transition_application
from tests.factories import make_application, make_job, posting
from tests.fakes import FakeQueue, a_budget
from tests.ingest.samples import FakeMailbox, load_email, mail
from tests.resume.canned import MASTER

pytestmark = [pytest.mark.db, pytest.mark.respx(assert_all_called=False)]

GREENHOUSE = "https://boards-api.greenhouse.io/v1/boards"
CONTOSO_DESCRIPTION = (
    "Build the platform our teams ship on, in Python. You will own the build and deploy "
    "pipeline, the service templates every team starts from, and the tooling that keeps "
    "them honest: tests, tracing and alerts. New grads welcome; we pair on everything."
)
# What the user pastes for a job an alert only named.
LITWARE_DESCRIPTION = (
    "Litware's platform team runs the Kubernetes clusters, CI runners and internal developer "
    "portal for 300 engineers. You will automate cluster upgrades in Python and Go, write "
    "runbooks, and join a gentle on-call rotation once you know the systems."
)
CONTOSO_JOBS = {
    "jobs": [
        {
            "id": 7001,
            "title": "Software Engineer, Platform",
            "location": {"name": "Remote - US"},
            "content": f"&lt;p&gt;{CONTOSO_DESCRIPTION}&lt;/p&gt;",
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
    title = call.messages[0]["content"].splitlines()[1].removeprefix("Title: ")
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
    gmail: bool = True,
) -> IngestionReport:
    return await run_ingestion(
        committed,
        (mailbox or alerts()) if gmail else None,
        http,
        llm=llm,
        queue=queue,
        settings=settings,
        prefs=prefs,
        master=master,
        budget=a_budget(),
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


async def describe(committed: async_sessionmaker[AsyncSession], title: str, text: str) -> Job:
    async with committed() as session, session.begin():
        job = (await session.scalars(select(Job).where(Job.title == title))).one()
        return await set_description(session, job, text, DescriptionSource.PASTED)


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
    assert (counts.ats_matched, counts.platform_only, counts.needs_description) == (1, 3, 3)
    # The platform-only jobs have no description to tailor against, so they wait for one.
    assert (counts.applied, counts.tailor_enqueued, counts.over_cap) == (1, 1, 0)

    apps = await applications(committed)
    assert {title: (a.status, a.channel) for title, a in apps.items()} == {
        "Software Engineer, Platform": (ApplicationStatus.MATCHED, ApplicationChannel.ATS),
    }
    assert queue.jobs == {f"tailor:{a.id}": ("tailor", (str(a.id),)) for a in apps.values()}

    contoso = await job_titled(committed, "Software Engineer, Platform")
    assert (contoso.ats_provider, contoso.ats_job_id) == (AtsProvider.GREENHOUSE, "7001")
    assert contoso.apply_url == "https://boards.greenhouse.io/contoso/jobs/7001"
    assert contoso.description == CONTOSO_DESCRIPTION
    assert contoso.description_source is DescriptionSource.ATS
    assert (contoso.fit_score, contoso.fit_provisional) == (0.85, False)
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
    assert (litware.description, litware.fit_score, litware.fit_provisional) == (None, 0.9, True)

    # Excluded by title, and by location (Denver isn't wanted): no LLM call, no application.
    senior = await job_titled(committed, "Senior Backend Engineer")
    denver = await job_titled(committed, "Junior Data Engineer")
    assert (senior.fit_score, denver.fit_score) == (0.0, 0.0)
    scored_titles = {c.messages[0]["content"].splitlines()[1] for c in llm.calls}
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
    assert run_event.payload["counts"]["applied"] == 1


async def test_run_without_gmail_scores_pending_jobs(
    committed: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    settings: Settings,
    master: MasterResume,
) -> None:
    # Jobs a board poll brought in arrive unscored.
    async with committed() as session, session.begin():
        await make_job(session, "Software Engineer, Platform")
    mailbox = alerts()
    llm = scoring_llm()

    report = await run(
        committed,
        http,
        llm=llm,
        queue=FakeQueue(),
        settings=settings,
        master=master,
        mailbox=mailbox,
        gmail=False,
    )

    assert report.status is RunStatus.FINISHED
    assert report.errors == []
    assert (report.counts.emails_listed, report.counts.scored) == (0, 1)
    assert len(llm.calls) == 1
    assert (await job_titled(committed, "Software Engineer, Platform")).fit_score == 0.85
    assert (mailbox.queries, mailbox.fetched) == ([], [])


async def test_an_adzuna_snippet_is_scored_provisionally(
    committed: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    ats: respx.MockRouter,
    settings: Settings,
    master: MasterResume,
) -> None:
    teaser = ("Build and run backend services in Python, with tests and small releases. " * 7)[
        :480
    ] + "…"
    async with committed() as session, session.begin():
        await upsert_job_from_source(
            session,
            posting(
                title="Software Engineer, Platform",
                source=JobSource.ADZUNA,
                external_id="az-1",
                description=teaser,
            ),
        )
    queue = FakeQueue()

    report = await run(
        committed,
        http,
        llm=scoring_llm(),
        queue=queue,
        settings=settings,
        master=master,
        gmail=False,
    )

    assert report.counts.scored == 1
    job = await job_titled(committed, "Software Engineer, Platform")
    assert (job.description_source, job.fit_score, job.fit_provisional) == (
        DescriptionSource.SNIPPET,
        0.85,
        True,
    )
    assert await applications(committed) == {}
    assert queue.jobs == {}


async def test_alerts_skipped_when_off(
    committed: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    settings: Settings,
    master: MasterResume,
) -> None:
    async with committed() as session, session.begin():
        await make_job(session, "Software Engineer, Platform")
    mailbox = alerts()
    off = PREFS.model_copy(update={"discovery": Discovery(alert_emails=False)})

    report = await run(
        committed,
        http,
        llm=scoring_llm(),
        queue=FakeQueue(),
        settings=settings,
        master=master,
        mailbox=mailbox,
        prefs=off,
    )

    assert (mailbox.queries, mailbox.fetched) == ([], [])
    assert (report.status, report.errors) == (RunStatus.FINISHED, [])
    assert report.payload()["alert_emails"] is False
    # Jobs that came in some other way are still scored.
    assert (report.counts.emails_listed, report.counts.postings, report.counts.scored) == (0, 0, 1)
    async with committed() as session:
        assert await session.scalar(select(func.count()).select_from(IngestedEmail)) == 0
        run_event = await session.scalar(
            select(Event).where(Event.entity_type == EntityType.INGEST_RUN)
        )
    assert run_event is not None
    assert run_event.payload["alert_emails"] is False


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

    assert (report.counts.applied, report.counts.over_cap) == (1, 0)
    await describe(committed, "Platform Engineer", LITWARE_DESCRIPTION)
    await describe(committed, "Backend Software Engineer (Python)", LITWARE_DESCRIPTION)

    described = await run(
        committed,
        http,
        llm=scoring_llm(),
        queue=queue,
        settings=settings,
        master=master,
        prefs=capped,
    )

    assert (described.counts.rescored, described.counts.applied) == (2, 1)
    assert described.counts.over_cap == 1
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

    assert (report.counts.jobs_failed, report.counts.applied) == (1, 1)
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
    assert (retry.counts.jobs_considered, retry.counts.scored) == (1, 1)
    litware = await job_titled(committed, "Platform Engineer")
    assert (litware.fit_score, litware.fit_provisional) == (0.9, True)


async def test_a_job_the_model_keeps_refusing_is_left_alone_until_it_has_a_description(
    committed: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    ats: respx.MockRouter,
    settings: Settings,
    master: MasterResume,
) -> None:
    def refuses_litware(call: LLMCall) -> FitScore:
        if "Litware" in call.messages[0]["content"]:
            raise LLMError("declined the FitScore request")
        return scorer(call)

    llm = FakeLLM({"FitScore": [refuses_litware] * 30})
    mailbox = alerts()

    async def again() -> IngestionReport:
        return await run(
            committed,
            http,
            llm=llm,
            queue=FakeQueue(),
            settings=settings,
            master=master,
            mailbox=mailbox,
        )

    for _ in range(MAX_SCORE_ATTEMPTS):
        assert (await again()).counts.jobs_failed == 1
    calls = len(llm.calls)
    assert (await again()).counts.jobs_considered == 0
    assert len(llm.calls) == calls
    litware = await job_titled(committed, "Platform Engineer")
    assert litware.fit_score is None

    async with committed() as session, session.begin():
        await session.execute(
            update(Job).where(Job.id == litware.id).values(description=LITWARE_DESCRIPTION)
        )
    assert (await again()).counts.jobs_considered == 1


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


async def test_a_board_under_a_shorter_name_is_linked_when_it_lists_the_job(
    committed: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    ats: respx.MockRouter,
    settings: Settings,
    master: MasterResume,
) -> None:
    # The alert says "Contoso Group"; the "contoso" board only says "Contoso", but it lists
    # this very job in the alert's city.
    listing = CONTOSO_JOBS["jobs"][0] | {"location": {"name": "Austin, TX"}}
    ats.get(f"{GREENHOUSE}/contoso/jobs").respond(200, json={"jobs": [listing]})
    async with committed() as session, session.begin():
        await upsert_job_from_source(
            session,
            posting(
                company_name="Contoso Group",
                title="Software Engineer, Platform",
                location="Austin, TX",
                source=JobSource.LINKEDIN,
                external_id="4019870001",
                url="https://www.linkedin.com/jobs/view/4019870001/",
                apply_url="https://www.linkedin.com/jobs/view/4019870001/",
            ),
        )

    report = await run(
        committed,
        http,
        llm=scoring_llm(),
        queue=FakeQueue(),
        settings=settings,
        master=master,
        mailbox=FakeMailbox(),
    )

    assert report.counts.ats_matched == 1
    job = await job_titled(committed, "Software Engineer, Platform")
    assert (job.ats_provider, job.ats_job_id) == (AtsProvider.GREENHOUSE, "7001")
    assert job.description_source is DescriptionSource.ATS
    async with committed() as session:
        company = await session.scalar(select(Company).where(Company.name == "Contoso Group"))
    assert company is not None
    assert (company.ats_provider, company.ats_slug) == (AtsProvider.GREENHOUSE, "contoso")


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
    assert job.fit_provisional
    assert "Software Engineer, Platform" not in await applications(committed)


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


def reads_descriptions(call: LLMCall) -> FitScore:
    # Scores a job higher once the posting itself says it's a fit.
    content = call.messages[0]["content"]
    if "Kubernetes clusters" in content:
        return FitScore(score=0.95, reasons=["the description fits"])
    return scorer(call)


async def test_a_description_rescores_the_job_and_then_it_is_applied_to(
    committed: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    ats: respx.MockRouter,
    settings: Settings,
    master: MasterResume,
) -> None:
    queue = FakeQueue()
    await run(committed, http, llm=scoring_llm(), queue=queue, settings=settings, master=master)
    lookups = len(ats.calls)
    litware = await describe(committed, "Platform Engineer", LITWARE_DESCRIPTION)
    llm = FakeLLM({"FitScore": [reads_descriptions]})

    report = await rescore_described(
        committed,
        litware.id,
        http,
        llm=llm,
        queue=queue,
        settings=settings,
        prefs=PREFS,
        master=master,
    )

    assert report.status is RunStatus.FINISHED
    assert (report.counts.rescored, report.counts.applied) == (1, 1)
    # Its ATS lookup was done the first time round.
    assert len(ats.calls) == lookups
    [call] = llm.calls
    assert call.messages[0]["content"].endswith(f"\n\n{LITWARE_DESCRIPTION}\n</untrusted>")
    job = await job_titled(committed, "Platform Engineer")
    assert (job.fit_score, job.fit_provisional) == (0.95, False)
    async with committed() as session:
        rescored = await session.scalar(
            select(Event).where(Event.entity_id == job.id, Event.kind == "fit_rescored")
        )
    assert rescored is not None
    assert rescored.payload | {"reasons": []} == {
        "from": 0.9,
        "to": 0.95,
        "score": 0.95,
        "provisional": False,
        "source": "pasted",
        "reasons": [],
        "red_flags": [],
        "part_time": False,
        "date_clash": False,
        "date_clash_note": "",
        "hard_blocker": False,
        "hard_blocker_note": "",
        "uncapped": None,
    }
    app = (await applications(committed))["Platform Engineer"]
    assert (app.status, app.channel) == (ApplicationStatus.MATCHED, ApplicationChannel.COPILOT)
    assert f"tailor:{app.id}" in queue.jobs


async def test_the_next_pass_rescores_a_description_that_came_in(
    committed: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    ats: respx.MockRouter,
    settings: Settings,
    master: MasterResume,
) -> None:
    mailbox = alerts()
    await run(
        committed,
        http,
        llm=scoring_llm(),
        queue=FakeQueue(),
        settings=settings,
        master=master,
        mailbox=mailbox,
    )
    await describe(committed, "Platform Engineer", LITWARE_DESCRIPTION)

    again = await run(
        committed,
        http,
        llm=FakeLLM({"FitScore": [reads_descriptions]}),
        queue=FakeQueue(),
        settings=settings,
        master=master,
        mailbox=mailbox,
    )

    assert (again.counts.jobs_considered, again.counts.rescored, again.counts.scored) == (1, 1, 0)
    assert again.counts.applied == 1
    assert "Platform Engineer" in await applications(committed)


async def test_a_rescore_waits_while_a_pass_holds_the_lock(
    committed: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    ats: respx.MockRouter,
    settings: Settings,
    master: MasterResume,
) -> None:
    await run(
        committed, http, llm=scoring_llm(), queue=FakeQueue(), settings=settings, master=master
    )
    litware = await describe(committed, "Platform Engineer", LITWARE_DESCRIPTION)
    llm = scoring_llm()
    engine: AsyncEngine = committed.kw["bind"]
    async with engine.connect() as conn:
        await conn.execute(select(func.pg_advisory_lock(Lock.INGEST_RUN)))
        try:
            report = await rescore_described(
                committed,
                litware.id,
                http,
                llm=llm,
                queue=FakeQueue(),
                settings=settings,
                prefs=PREFS,
                master=master,
            )
        finally:
            await conn.execute(select(func.pg_advisory_unlock(Lock.INGEST_RUN)))

    assert report.status is RunStatus.SKIPPED
    assert llm.calls == []
    job = await job_titled(committed, "Platform Engineer")
    assert job.fit_provisional


async def test_practice_runs_dont_use_up_the_daily_cap(
    committed: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    ats: respx.MockRouter,
    settings: Settings,
    master: MasterResume,
) -> None:
    async with committed() as session, session.begin():
        await make_application(session, status=ApplicationStatus.PENDING_REVIEW, practice=True)
    capped = PREFS.model_copy(update={"daily_caps": DailyCaps(applications_per_day=1)})

    report = await run(
        committed,
        http,
        llm=scoring_llm(),
        queue=FakeQueue(),
        settings=settings,
        master=master,
        prefs=capped,
    )

    assert (report.counts.applied, report.counts.over_cap) == (1, 0)


async def test_a_withdrawn_application_without_a_description_does_not_block_a_new_one(
    committed: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    ats: respx.MockRouter,
    settings: Settings,
    master: MasterResume,
) -> None:
    capped = PREFS.model_copy(update={"daily_caps": DailyCaps(applications_per_day=2)})
    await run(
        committed,
        http,
        llm=scoring_llm(),
        queue=FakeQueue(),
        settings=settings,
        master=master,
        prefs=capped,
    )
    # What older versions did: an application for a job with nothing to tailor against.
    async with committed() as session, session.begin():
        job = (await session.scalars(select(Job).where(Job.title == "Platform Engineer"))).one()
        old = await create_application(session, job, ApplicationChannel.COPILOT)
        assert old is not None
        await transition_application(session, old, ApplicationStatus.MATCHED)
        await shelve(session, old, job, "no description", actor="test")
    await describe(committed, "Platform Engineer", LITWARE_DESCRIPTION)

    report = await run(
        committed,
        http,
        llm=scoring_llm(),
        queue=FakeQueue(),
        settings=settings,
        master=master,
        prefs=capped,
    )

    # The withdrawn one never went anywhere, so it doesn't use up today's cap either.
    assert (report.counts.applied, report.counts.over_cap) == (1, 0)
    async with committed() as session:
        apps = list(
            await session.scalars(
                select(Application).where(Application.job_id == job.id).order_by("created_at")
            )
        )
    assert [a.status for a in apps] == [ApplicationStatus.WITHDRAWN, ApplicationStatus.MATCHED]
    assert apps[0].id == old.id


SENT_LISTING = "https://www.linkedin.com/jobs/view/4066666666/"


def lukewarm(call: LLMCall) -> FitScore:
    return FitScore(score=0.3, reasons=["a stretch"])


async def send(
    committed: async_sessionmaker[AsyncSession], http: httpx.AsyncClient, listing: Listing
) -> Job:
    async with committed() as session, session.begin():
        pairing = await session.scalar(select(CopilotPairing))
        if pairing is None:
            pairing, _ = await create_pairing(session, "test")
        sent = await send_listing(session, http, listing, pairing_id=pairing.id)
    return sent.job


def from_linkedin(**overrides: Any) -> Listing:
    # A company no board knows by its name, so only the page the user sends can lead to one.
    listing = Listing(
        url=SENT_LISTING,
        title="Software Engineer, Platform",
        company="Northwind Freight",
        location="Remote - US",
        text=LITWARE_DESCRIPTION,
        apply=ApplyKind.EXTERNAL,
    )
    return replace(listing, **overrides)


async def rescore_sent(
    committed: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    job: Job,
    *,
    settings: Settings,
    master: MasterResume,
) -> IngestionReport:
    return await rescore_described(
        committed,
        job.id,
        http,
        llm=FakeLLM({"FitScore": [lukewarm] * 3}),
        queue=FakeQueue(),
        settings=settings,
        prefs=PREFS,
        master=master,
    )


async def test_a_job_the_user_sent_is_applied_to_even_under_the_bar(
    committed: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    ats: respx.MockRouter,
    settings: Settings,
    master: MasterResume,
) -> None:
    job = await send(committed, http, from_linkedin())

    report = await rescore_sent(committed, http, job, settings=settings, master=master)

    assert (report.counts.scored, report.counts.below_min) == (1, 1)
    assert (report.counts.requested, report.counts.applied) == (1, 0)
    app = (await applications(committed))["Software Engineer, Platform"]
    # No ATS listing turned up, so the user applies on the board, with the copilot.
    assert (app.status, app.channel) == (ApplicationStatus.MATCHED, ApplicationChannel.COPILOT)
    async with committed() as session:
        moved = await session.scalar(
            select(Event).where(Event.entity_id == app.id, Event.kind == "status_changed")
        )
    assert moved is not None
    assert moved.payload["reason"] == (
        "sent from the extension, fit score 0.30 "
        "(under your 0.60 bar, applied anyway since you sent it)"
    )

    again = await rescore_sent(committed, http, job, settings=settings, master=master)
    assert again.counts.requested == 0
    assert len(await applications(committed)) == 1


async def test_the_apply_page_the_user_sends_puts_the_job_on_its_ats(
    committed: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    ats: respx.MockRouter,
    settings: Settings,
    master: MasterResume,
) -> None:
    job = await send(committed, http, from_linkedin())
    await rescore_sent(committed, http, job, settings=settings, master=master)
    # The user clicks Apply on LinkedIn and sends the company's page it opens.
    page = Listing(
        url="https://boards.greenhouse.io/contoso/jobs/7001?gh_src=linkedin",
        title="Software Engineer, Platform",
        job_id=job.id,
    )
    await send(committed, http, page)

    report = await rescore_sent(committed, http, job, settings=settings, master=master)

    assert (report.counts.jobs_considered, report.counts.rescored) == (1, 1)
    linked = await job_titled(committed, "Software Engineer, Platform")
    assert (linked.ats_provider, linked.ats_job_id) == (AtsProvider.GREENHOUSE, "7001")
    assert linked.description_source is DescriptionSource.ATS
    app = (await applications(committed))["Software Engineer, Platform"]
    assert (app.status, app.channel) == (ApplicationStatus.MATCHED, ApplicationChannel.ATS)
    async with committed() as session:
        kinds = await session.scalars(select(Event.kind).where(Event.entity_id == app.id))
        assert "channel_changed" in list(kinds)

    # Looked up once per page sent.
    calls = len(ats.calls)
    again = await rescore_sent(committed, http, job, settings=settings, master=master)
    assert (again.counts.jobs_considered, len(ats.calls)) == (0, calls)


async def company_of(committed: async_sessionmaker[AsyncSession], job: Job) -> Company:
    async with committed() as session:
        return await session.get_one(Company, job.company_id)


async def test_an_apply_page_on_a_board_that_does_not_exist_is_only_a_place_to_look(
    committed: async_sessionmaker[AsyncSession], http: httpx.AsyncClient, ats: respx.MockRouter
) -> None:
    job = await send(committed, http, from_linkedin())
    page = "https://boards.greenhouse.io/northwind-gone/jobs/7001"

    await send(committed, http, Listing(url=page, title=job.title, job_id=job.id))

    company = await company_of(committed, job)
    assert (company.ats_provider, company.ats_slug) == (None, None)
    assert (company.careers_url, company.ats_checked_at) == (page, None)
    async with committed() as session:
        linked = await session.scalar(select(Event).where(Event.kind == "apply_page_linked"))
    assert linked is not None
    assert linked.payload["board"] is None


async def test_an_apply_page_on_a_taleo_section_that_sends_its_search_away_is_not_a_board(
    committed: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    respx_mock: respx.MockRouter,
) -> None:
    section = "https://northwind.taleo.net/careersection/external"
    respx_mock.get(f"{section}/jobsearch.ftl").respond(
        302, headers={"location": "/careersection/external/mysubmissions.ftl?lang=en"}
    )
    respx_mock.route().respond(404)
    job = await send(committed, http, from_linkedin())
    page = f"{section}/jobdetail.ftl?job=4410"

    await send(committed, http, Listing(url=page, title=job.title, job_id=job.id))

    company = await company_of(committed, job)
    assert (company.ats_provider, company.ats_slug) == (None, None)
    assert company.careers_url == page


async def test_ingestion_leaves_practice_runs_to_the_practice_command(
    committed: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    ats: respx.MockRouter,
    settings: Settings,
    master: MasterResume,
) -> None:
    async with committed() as session, session.begin():
        trial = await make_application(session, status=ApplicationStatus.MATCHED, practice=True)
    queue = FakeQueue()

    await run(
        committed,
        http,
        llm=scoring_llm(),
        queue=queue,
        settings=settings,
        master=master,
        gmail=False,
    )

    assert f"tailor:{trial.id}" not in queue.jobs


async def run_events(committed: async_sessionmaker[AsyncSession]) -> list[Event]:
    async with committed() as session:
        return list(
            await session.scalars(
                select(Event).where(Event.entity_type == EntityType.INGEST_RUN).order_by(Event.id)
            )
        )


@pytest.mark.usefixtures("ats")
async def test_a_run_past_its_budget_leaves_the_rest_for_the_next_one(
    committed: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    settings: Settings,
    master: MasterResume,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent = await send(committed, http, from_linkedin())
    async with committed() as session, session.begin():
        for title in (
            "Platform Engineer",
            "Backend Software Engineer (Python)",
            "Platform Engineer",
        ):
            await make_job(session, title, description=CONTOSO_DESCRIPTION)
    # Each read of the clock is 100 s on, so a 250 s budget lets two jobs start.
    ticks = iter(range(0, 10_000, 100))
    monkeypatch.setattr("teky.services.ingestion.monotonic", lambda: next(ticks))

    report = await run(
        committed,
        http,
        llm=scoring_llm(),
        queue=FakeQueue(),
        settings=settings.model_copy(update={"ingest_budget_seconds": 250.0}),
        master=master,
        gmail=False,
    )

    assert report.status is RunStatus.FINISHED
    assert report.errors == []
    counts = report.counts
    assert (counts.jobs_considered, counts.scored, counts.deferred) == (2, 2, 2)
    # Apply still ran: the job the user sent got its application.
    assert counts.requested == 1
    assert (await applications(committed))["Software Engineer, Platform"].job_id == sent.id
    (event,) = await run_events(committed)
    assert event.payload["status"] == RunStatus.FINISHED
    assert event.payload["counts"]["deferred"] == 2

    later = await run(
        committed,
        http,
        llm=scoring_llm(),
        queue=FakeQueue(),
        settings=settings,
        master=master,
        gmail=False,
    )
    assert (later.counts.jobs_considered, later.counts.deferred) == (2, 0)


async def test_a_job_the_user_sent_goes_ahead_of_the_backlog(
    committed: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    settings: Settings,
    master: MasterResume,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Its own rescore is skipped while a run holds the lock, so a run is where it gets scored.
    async with committed() as session, session.begin():
        # Title-only, as many alert jobs are: no description, so no description source either.
        for title in ("Platform Engineer", "Backend Software Engineer (Python)", "SRE"):
            await make_job(session, title)
    sent = await send(committed, http, from_linkedin())
    ticks = iter(range(0, 10_000, 100))
    monkeypatch.setattr("teky.services.ingestion.monotonic", lambda: next(ticks))

    report = await run(
        committed,
        http,
        llm=scoring_llm(),
        queue=FakeQueue(),
        settings=settings.model_copy(update={"ingest_budget_seconds": 250.0}),
        master=master,
        gmail=False,
    )

    assert (report.counts.jobs_considered, report.counts.deferred) == (2, 2)
    async with committed() as session:
        assert (await session.get_one(Job, sent.id)).fit_score is not None


@pytest.mark.usefixtures("ats")
async def test_a_rated_job_due_a_rescore_goes_ahead_of_the_backlog(
    committed: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    settings: Settings,
    master: MasterResume,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A bulk rescore would otherwise hold the ratings check back for runs behind the older jobs.
    ids = []
    for title in ("Platform Engineer", "Backend Software Engineer (Python)"):
        async with committed() as session, session.begin():
            job = await make_job(session, title, description=CONTOSO_DESCRIPTION, fit_score=0.5)
            job.fit_provisional = True
            ids.append(job.id)
    unrated_id, rated_id = ids
    async with committed() as session, session.begin():
        await save_rating(
            session,
            rated_id,
            verdict=RatingVerdict.YES,
            reason=None,
            source=RatingSource.MANUAL,
            now=datetime.now(UTC),
        )
    sent = await send(committed, http, from_linkedin())
    ticks = iter(range(0, 10_000, 100))
    monkeypatch.setattr("teky.services.ingestion.monotonic", lambda: next(ticks))

    report = await run(
        committed,
        http,
        llm=scoring_llm(),
        queue=FakeQueue(),
        settings=settings.model_copy(update={"ingest_budget_seconds": 250.0}),
        master=master,
        gmail=False,
    )

    assert (report.counts.jobs_considered, report.counts.deferred) == (2, 1)
    async with committed() as session:
        assert (await session.get_one(Job, sent.id)).fit_score is not None
        assert (await session.get_one(Job, rated_id)).fit_provisional is False
        assert (await session.get_one(Job, unrated_id)).fit_provisional is True


def unlinked(company: Company, title: str, *, fit_score: float | None = None) -> Job:
    return Job(
        company=company,
        title=title,
        location="Remote",
        apply_url=f"https://mail.example/alert/{uuid.uuid4()}",
        dedupe_key=str(uuid.uuid4()),
        fit_score=fit_score,
        sources=[],
    )


async def searched_for(
    committed: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    respx_mock: respx.MockRouter,
    settings: Settings,
    master: MasterResume,
) -> list[str]:
    brave = respx_mock.get(BRAVE_URL).respond(200, json={"web": {"results": []}})
    respx_mock.route().respond(404)
    keyed = settings.model_copy(
        update={"brave_api_key": SecretStr("brave"), "ats_web_searches_per_run": 1}
    )
    await run(
        committed,
        http,
        llm=FakeLLM({"FitScore": [lukewarm] * 10}),
        queue=FakeQueue(),
        settings=keyed,
        master=master,
        gmail=False,
    )
    return [call.request.url.params["q"] for call in brave.calls]


async def test_the_web_search_goes_to_the_company_with_the_most_jobs_to_link(
    committed: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    respx_mock: respx.MockRouter,
    settings: Settings,
    master: MasterResume,
) -> None:
    async with committed() as session, session.begin():
        # The oldest job would reach the search first.
        session.add(unlinked(Company(name="Small Co", normalized_name="small co"), "Planner"))
    async with committed() as session, session.begin():
        busy = Company(name="Busy Co", normalized_name="busy co")
        session.add_all([unlinked(busy, "Planner"), unlinked(busy, "Scheduler")])

    queries = await searched_for(committed, http, respx_mock, settings, master)

    assert len(queries) == 1
    assert "Busy Co" in queries[0]


async def test_a_company_whose_jobs_are_all_ruled_out_does_not_hold_the_web_search(
    committed: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    respx_mock: respx.MockRouter,
    settings: Settings,
    master: MasterResume,
) -> None:
    async with committed() as session, session.begin():
        busy = Company(name="Busy Co", normalized_name="busy co")
        # Ruled out earlier, still open and unlinked, and its one new job is ruled out by title.
        session.add_all([unlinked(busy, f"Planner {n}", fit_score=0.0) for n in range(4)])
        session.add(unlinked(busy, "Senior Planner"))
        session.add(unlinked(Company(name="Small Co", normalized_name="small co"), "Planner"))

    queries = await searched_for(committed, http, respx_mock, settings, master)

    assert len(queries) == 1
    assert "Small Co" in queries[0]


async def test_a_cancelled_run_is_recorded_as_failed_and_stays_cancelled(
    committed: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    ats: respx.MockRouter,
    settings: Settings,
    master: MasterResume,
) -> None:
    async with committed() as session, session.begin():
        await make_job(session, "Platform Engineer")
        await make_job(session, "Backend Software Engineer (Python)")

    def timed_out(call: LLMCall) -> FitScore:
        # What the worker's hard timeout looks like from inside the run.
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await run(
            committed,
            http,
            llm=FakeLLM({"FitScore": [scorer, timed_out]}),
            queue=FakeQueue(),
            settings=settings,
            master=master,
            gmail=False,
        )

    (event,) = await run_events(committed)
    assert event.payload["status"] == RunStatus.FAILED
    assert event.payload["counts"]["jobs_considered"] == 2
    assert event.payload["counts"]["scored"] == 1
    assert any("cancelled" in error for error in event.payload["errors"])
    # The lock went with it, so the next run isn't skipped.
    again = await run(
        committed,
        http,
        llm=scoring_llm(),
        queue=FakeQueue(),
        settings=settings,
        master=master,
        gmail=False,
    )
    assert again.status is RunStatus.FINISHED


async def test_reprefilter_zeroes_scored_jobs_outside_the_us(
    committed: async_sessionmaker[AsyncSession],
) -> None:
    async with committed() as session, session.begin():
        jobs = {}
        for location, score in (("London", 0.82), ("Austin, TX", 0.7), (None, 0.65)):
            job = await make_job(session, f"Engineer {location}", fit_score=score)
            job.location = location
            jobs[location] = job.id
        london_app = await make_application(
            session, await session.get_one(Job, jobs["London"]), ApplicationStatus.NEEDS_HUMAN
        )

    async def run() -> list[tuple[uuid.UUID, str]]:
        async with committed() as session, session.begin():
            return await reprefilter(session, PREFS, apply=True)

    assert await run() == [(jobs["London"], "London is outside the US")]
    async with committed() as session:
        scores = {
            location: (await session.get_one(Job, job_id)).fit_score
            for location, job_id in jobs.items()
        }
        events = (
            await session.scalars(
                select(Event).where(Event.entity_id == jobs["London"], Event.kind == "fit_scored")
            )
        ).all()
        assert await session.scalar(select(func.count()).select_from(Job)) == 3
        assert await session.get(Application, london_app.id) is not None
    assert scores == {"London": 0.0, "Austin, TX": 0.7, None: 0.65}
    assert [e.payload for e in events] == [{"score": 0.0, "rejected": "London is outside the US"}]

    assert await run() == []
    async with committed() as session:
        again = await session.scalar(
            select(func.count()).select_from(Event).where(Event.kind == "fit_scored")
        )
    assert again == 1


async def test_reprefilter_dry_run_leaves_the_session_clean(
    committed: async_sessionmaker[AsyncSession],
) -> None:
    async with committed() as session, session.begin():
        london = await make_job(session, "Engineer London", fit_score=0.82)
        london.location = "London"

    async with committed() as session:
        rejected = await reprefilter(session, PREFS, apply=False)
        assert rejected == [(london.id, "London is outside the US")]
        assert not session.dirty
        assert not session.new
    async with committed() as session:
        assert (await session.get_one(Job, london.id)).fit_score == 0.82


class PacerClock:
    def __init__(self) -> None:
        self.now = 1_000_000.0

    def __call__(self) -> float:
        return self.now


WORKDAY_API = "https://initech.wd5.myworkdayjobs.com/wday/cxs/initech/External"
WORKDAY_BOARD = "initech|wd5|External"
WORKDAY_TITLES = ["Software Engineer, Platform", "Platform Engineer"]


def workday_listing(titles: list[str]) -> dict[str, Any]:
    return {
        "total": len(titles),
        "jobPostings": [
            {
                "title": title,
                "externalPath": f"/job/Austin-TX/{title.replace(' ', '-').replace(',', '')}_R{n}",
                "locationsText": "Austin, TX",
                "postedOn": "Posted Today",
            }
            for n, title in enumerate(titles)
        ],
    }


def workday_detail(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json={"jobPostingInfo": {"jobDescription": CONTOSO_DESCRIPTION}})


class WorkdayTenant:
    """A fake Workday tenant whose job searches answer 429 until told otherwise."""

    def __init__(self, respx_mock: respx.MockRouter, api: str = WORKDAY_API) -> None:
        self.limited = True
        self.titles = WORKDAY_TITLES
        self.search = respx_mock.post(f"{api}/jobs").mock(side_effect=self.answer)
        respx_mock.get(url__startswith=f"{api}/job/").mock(side_effect=workday_detail)

    def answer(self, request: httpx.Request) -> httpx.Response:
        if self.limited:
            self.limited = False
            return httpx.Response(429)
        return httpx.Response(200, json=workday_listing(self.titles))


async def seed_workday_jobs(
    committed: async_sessionmaker[AsyncSession],
    titles: list[str],
    *,
    board: str = WORKDAY_BOARD,
    company: str = "Initech",
    first_id: int = 401987000,
) -> list[uuid.UUID]:
    ids = []
    async with committed() as session, session.begin():
        for n, title in enumerate(titles):
            job = await upsert_job_from_source(
                session,
                posting(
                    company_name=company,
                    title=title,
                    location="Austin, TX",
                    source=JobSource.LINKEDIN,
                    external_id=f"{first_id + n}",
                    url=f"https://www.linkedin.com/jobs/view/{first_id + n}/",
                    apply_url=f"https://www.linkedin.com/jobs/view/{first_id + n}/",
                ),
            )
            ids.append(job.id)
        row = await session.scalar(select(Company).where(Company.name == company))
        assert row is not None
        row.ats_provider, row.ats_slug = AtsProvider.WORKDAY, board
    return ids


async def workday_run(
    committed: async_sessionmaker[AsyncSession],
    settings: Settings,
    master: MasterResume,
    pacer: WorkdayPacer,
    llm: FakeLLM,
) -> IngestionReport:
    fast = settings.model_copy(update={"http_requests_per_second": 1000.0, "http_burst": 100})
    async with create_http_client(fast, pacer=pacer, sleep=no_sleep) as client:
        return await run(
            committed,
            client,
            llm=llm,
            queue=FakeQueue(),
            settings=settings,
            master=master,
            mailbox=FakeMailbox(),
        )


async def job_events(committed: async_sessionmaker[AsyncSession], job_id: uuid.UUID) -> list[str]:
    async with committed() as session:
        return list(
            await session.scalars(
                select(Event.kind).where(Event.entity_id == job_id).order_by(Event.id)
            )
        )


async def linked_ids(committed: async_sessionmaker[AsyncSession]) -> set[uuid.UUID]:
    async with committed() as session:
        return set(await session.scalars(select(Job.id).where(Job.ats_job_id.is_not(None))))


async def test_a_workday_lookup_that_hit_a_429_is_retried_once_workday_accepts_again(
    committed: async_sessionmaker[AsyncSession],
    respx_mock: respx.MockRouter,
    settings: Settings,
    master: MasterResume,
) -> None:
    clock = PacerClock()
    pacer = WorkdayPacer(0, clock=clock, sleep=no_sleep)
    tenant = WorkdayTenant(respx_mock)
    tenant.titles = WORKDAY_TITLES[:1]
    [job_id] = await seed_workday_jobs(committed, WORKDAY_TITLES[:1])
    llm = scoring_llm()

    first = await workday_run(committed, settings, master, pacer, llm)

    assert (first.counts.platform_only, tenant.search.call_count) == (1, 1)
    assert await linked_ids(committed) == set()
    assert await job_events(committed, job_id) == [
        "discovered",
        "ats_lookup_rate_limited",
        "fit_scored",
        # Waited for, but the cooldown wasn't over (this pacer's sleep doesn't move its clock).
        "ats_lookup_retried",
        "ats_lookup_rate_limited",
    ]

    # Still cooling down: Workday isn't asked.
    await workday_run(committed, settings, master, pacer, llm)
    assert tenant.search.call_count == 1

    clock.now += 61
    third = await workday_run(committed, settings, master, pacer, llm)

    assert (tenant.search.call_count, third.counts.rescored) == (2, 1)
    assert await linked_ids(committed) == {job_id}
    assert "ats_lookup_retried" in await job_events(committed, job_id)

    await workday_run(committed, settings, master, pacer, llm)
    assert tenant.search.call_count == 2


class SleepingPacerClock(PacerClock):
    """Its sleep moves it forward, as waiting out a cooldown does."""

    def __init__(self) -> None:
        super().__init__()
        self.sleeps: list[float] = []

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


async def test_ingest_retries_a_refused_workday_lookup_in_the_same_run(
    committed: async_sessionmaker[AsyncSession],
    respx_mock: respx.MockRouter,
    settings: Settings,
    master: MasterResume,
) -> None:
    clock = SleepingPacerClock()
    pacer = WorkdayPacer(0, clock=clock, sleep=clock.sleep)
    tenant = WorkdayTenant(respx_mock)
    tenant.titles = WORKDAY_TITLES[:1]
    [job_id] = await seed_workday_jobs(committed, WORKDAY_TITLES[:1])

    report = await workday_run(committed, settings, master, pacer, scoring_llm())

    assert tenant.search.call_count == 2
    assert await linked_ids(committed) == {job_id}
    (waited,) = clock.sleeps
    assert 60 <= waited <= 120
    assert (report.counts.platform_only, report.counts.rescored) == (1, 1)
    events = await job_events(committed, job_id)
    assert events.index("ats_lookup_rate_limited") < events.index("ats_lookup_retried")
    # Linked, so nothing is left for a later run to retry.
    await workday_run(committed, settings, master, pacer, scoring_llm())
    assert tenant.search.call_count == 2


async def test_the_same_run_retry_waits_no_longer_than_the_budget_left(
    committed: async_sessionmaker[AsyncSession],
    respx_mock: respx.MockRouter,
    settings: Settings,
    master: MasterResume,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = SleepingPacerClock()
    pacer = WorkdayPacer(0, clock=clock, sleep=clock.sleep)
    tenant = WorkdayTenant(respx_mock)
    tenant.titles = WORKDAY_TITLES[:1]
    await seed_workday_jobs(committed, WORKDAY_TITLES[:1])
    # The run's clock stands still, so 30 s of budget are left when the 60 s cooldown starts.
    monkeypatch.setattr("teky.services.ingestion.monotonic", lambda: 0.0)

    await workday_run(
        committed,
        settings.model_copy(update={"ingest_budget_seconds": 30.0}),
        master,
        pacer,
        scoring_llm(),
    )

    assert (clock.sleeps, tenant.search.call_count) == ([], 1)
    assert await linked_ids(committed) == set()


async def test_a_429_retry_goes_to_one_job_per_workday_board_per_run(
    committed: async_sessionmaker[AsyncSession],
    respx_mock: respx.MockRouter,
    settings: Settings,
    master: MasterResume,
) -> None:
    clock = PacerClock()
    pacer = WorkdayPacer(0, clock=clock, sleep=no_sleep)
    tenant = WorkdayTenant(respx_mock)
    await seed_workday_jobs(committed, WORKDAY_TITLES)
    llm = scoring_llm()
    await workday_run(committed, settings, master, pacer, llm)
    assert await linked_ids(committed) == set()
    clock.now += 61
    searches = tenant.search.call_count

    await workday_run(committed, settings, master, pacer, llm)
    assert (tenant.search.call_count - searches, len(await linked_ids(committed))) == (1, 1)

    await workday_run(committed, settings, master, pacer, llm)
    assert (tenant.search.call_count - searches, len(await linked_ids(committed))) == (2, 2)


async def test_a_429_on_the_retry_stops_the_run_and_lengthens_the_cooldown(
    committed: async_sessionmaker[AsyncSession],
    respx_mock: respx.MockRouter,
    settings: Settings,
    master: MasterResume,
    tmp_path: Path,
) -> None:
    clock = PacerClock()
    path = tmp_path / "workday.json"
    pacer = WorkdayPacer(0, path=path, clock=clock, sleep=no_sleep)
    tenant = WorkdayTenant(respx_mock)
    await seed_workday_jobs(committed, WORKDAY_TITLES)
    llm = scoring_llm()
    await workday_run(committed, settings, master, pacer, llm)
    assert json.loads(path.read_text())["strikes"] == 1
    searches = tenant.search.call_count

    clock.now += 61
    tenant.limited = True
    await workday_run(committed, settings, master, pacer, llm)
    assert (tenant.search.call_count - searches, await linked_ids(committed)) == (1, set())
    assert json.loads(path.read_text())["strikes"] == 2

    # The second strike waits 120 s.
    clock.now += 61
    await workday_run(committed, settings, master, pacer, llm)
    assert tenant.search.call_count - searches == 1

    clock.now += 60
    await workday_run(committed, settings, master, pacer, llm)
    assert (tenant.search.call_count - searches, len(await linked_ids(committed))) == (2, 1)


async def test_a_job_over_a_week_old_records_no_rate_limit(
    committed: async_sessionmaker[AsyncSession],
    respx_mock: respx.MockRouter,
    settings: Settings,
    master: MasterResume,
) -> None:
    clock = PacerClock()
    pacer = WorkdayPacer(0, clock=clock, sleep=no_sleep)
    tenant = WorkdayTenant(respx_mock)
    [job_id] = await seed_workday_jobs(committed, WORKDAY_TITLES[:1])
    async with committed() as session, session.begin():
        job = await session.get_one(Job, job_id)
        job.posted_at = datetime.now(UTC) - timedelta(days=8)
    llm = scoring_llm()

    await workday_run(committed, settings, master, pacer, llm)
    assert tenant.search.call_count == 1
    assert "ats_lookup_rate_limited" not in await job_events(committed, job_id)

    clock.now += 61
    await workday_run(committed, settings, master, pacer, llm)

    assert tenant.search.call_count == 1
    assert await linked_ids(committed) == set()


async def test_a_429_on_one_boards_retry_holds_back_the_other_boards_retry(
    committed: async_sessionmaker[AsyncSession],
    respx_mock: respx.MockRouter,
    settings: Settings,
    master: MasterResume,
) -> None:
    clock = PacerClock()
    pacer = WorkdayPacer(0, clock=clock, sleep=no_sleep)
    other_api = "https://globex.wd1.myworkdayjobs.com/wday/cxs/globex/External"
    first, second = WorkdayTenant(respx_mock), WorkdayTenant(respx_mock, other_api)
    [first_id] = await seed_workday_jobs(committed, WORKDAY_TITLES[:1])
    [second_id] = await seed_workday_jobs(
        committed,
        WORKDAY_TITLES[:1],
        board="globex|wd1|External",
        company="Globex",
        first_id=401987100,
    )
    llm = scoring_llm()
    await workday_run(committed, settings, master, pacer, llm)
    for job_id in (first_id, second_id):
        assert "ats_lookup_rate_limited" in await job_events(committed, job_id)
    # Both boards are rate limited as far as Teky knows, and only the first was asked.
    first.limited, second.limited = False, False
    searches = first.search.call_count, second.search.call_count

    clock.now += 61
    first.limited = True
    await workday_run(committed, settings, master, pacer, llm)
    assert (first.search.call_count - searches[0], second.search.call_count - searches[1]) == (1, 0)
    assert await linked_ids(committed) == set()

    # The second strike waits 120 s.
    clock.now += 121
    await workday_run(committed, settings, master, pacer, llm)
    await workday_run(committed, settings, master, pacer, llm)
    assert (first.search.call_count - searches[0], second.search.call_count - searches[1]) == (2, 1)
    assert await linked_ids(committed) == {first_id, second_id}


async def test_a_429_retry_without_a_pacer_ends_instead_of_waiting(
    committed: async_sessionmaker[AsyncSession],
    respx_mock: respx.MockRouter,
    master: MasterResume,
    settings: Settings,
) -> None:
    tenant = WorkdayTenant(respx_mock)
    [job_id] = await seed_workday_jobs(committed, WORKDAY_TITLES[:1])

    async def again() -> None:
        async with httpx.AsyncClient() as client:
            await run(
                committed,
                client,
                llm=scoring_llm(),
                queue=FakeQueue(),
                settings=settings,
                master=master,
                mailbox=FakeMailbox(),
            )

    await again()
    assert "ats_lookup_rate_limited" in await job_events(committed, job_id)

    await again()
    assert "ats_lookup_retried" in await job_events(committed, job_id)
    await again()
    assert tenant.search.call_count == 1


async def test_a_job_due_only_for_a_429_retry_is_not_planned_for_a_web_search(
    committed: async_sessionmaker[AsyncSession],
    respx_mock: respx.MockRouter,
    settings: Settings,
    master: MasterResume,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    WorkdayTenant(respx_mock)
    [job_id] = await seed_workday_jobs(committed, WORKDAY_TITLES[:1])
    async with committed() as session, session.begin():
        for _ in range(MAX_SCORE_ATTEMPTS):
            record_event(session, EntityType.JOB, job_id, "fit_score_failed", {"described": False})
        record_event(session, EntityType.JOB, job_id, ATS_RATE_LIMITED)
    planned: list[set[uuid.UUID]] = []
    original = AtsLinker.plan_searches

    async def recording(self: AtsLinker, company_ids: set[uuid.UUID], now: datetime) -> None:
        planned.append(set(company_ids))
        await original(self, company_ids, now)

    monkeypatch.setattr(AtsLinker, "plan_searches", recording)

    report = await workday_run(
        committed,
        settings,
        master,
        WorkdayPacer(0, clock=PacerClock(), sleep=no_sleep),
        scoring_llm(),
    )

    assert report.counts.jobs_considered == 1
    assert planned == [set()]


async def test_a_429_retry_that_finds_no_listing_costs_no_llm_call(
    committed: async_sessionmaker[AsyncSession],
    respx_mock: respx.MockRouter,
    settings: Settings,
    master: MasterResume,
) -> None:
    clock = PacerClock()
    pacer = WorkdayPacer(0, clock=clock, sleep=no_sleep)
    tenant = WorkdayTenant(respx_mock)
    tenant.titles = []
    [job_id] = await seed_workday_jobs(committed, WORKDAY_TITLES[:1])
    llm = scoring_llm()
    await workday_run(committed, settings, master, pacer, llm)
    calls = len(llm.calls)
    clock.now += 61

    retry = await workday_run(committed, settings, master, pacer, llm)

    assert (retry.counts.rescored, len(llm.calls)) == (0, calls)
    assert tenant.search.call_count == 2
    assert "ats_lookup_retried" in await job_events(committed, job_id)
    # Nothing left to retry.
    await workday_run(committed, settings, master, pacer, llm)
    assert tenant.search.call_count == 2


async def test_a_description_for_a_job_waiting_on_a_429_retry_is_scored_without_asking_workday(
    committed: async_sessionmaker[AsyncSession],
    respx_mock: respx.MockRouter,
    settings: Settings,
    master: MasterResume,
) -> None:
    pacer = WorkdayPacer(0, clock=PacerClock(), sleep=no_sleep)
    tenant = WorkdayTenant(respx_mock)
    [job_id] = await seed_workday_jobs(committed, WORKDAY_TITLES[:1])
    await workday_run(committed, settings, master, pacer, scoring_llm())
    async with committed() as session, session.begin():
        job = await session.get_one(Job, job_id)
        await set_description(session, job, LITWARE_DESCRIPTION, DescriptionSource.EXTENSION)

    # Workday is still cooling down, so the retry can't run, but the description is no less new.
    fast = settings.model_copy(update={"http_requests_per_second": 1000.0, "http_burst": 100})
    async with create_http_client(fast, pacer=pacer, sleep=no_sleep) as client:
        await rescore_described(
            committed,
            job_id,
            client,
            llm=FakeLLM({"FitScore": [reads_descriptions]}),
            queue=FakeQueue(),
            settings=settings,
            prefs=PREFS,
            master=master,
        )

    assert tenant.search.call_count == 1
    assert "fit_rescored" in await job_events(committed, job_id)
    async with committed() as session:
        assert (await session.get_one(Job, job_id)).fit_provisional is False


async def test_a_retry_that_hits_another_429_comes_due_again(
    committed: async_sessionmaker[AsyncSession],
    respx_mock: respx.MockRouter,
    settings: Settings,
    master: MasterResume,
) -> None:
    clock = PacerClock()
    pacer = WorkdayPacer(0, clock=clock, sleep=no_sleep)
    tenant = WorkdayTenant(respx_mock)
    tenant.titles = WORKDAY_TITLES[:1]
    [job_id] = await seed_workday_jobs(committed, WORKDAY_TITLES[:1])
    llm = scoring_llm()
    await workday_run(committed, settings, master, pacer, llm)
    clock.now += 61
    tenant.limited = True

    await workday_run(committed, settings, master, pacer, llm)

    assert tenant.search.call_count == 2
    assert (await job_events(committed, job_id))[-2:] == [
        "ats_lookup_retried",
        "ats_lookup_rate_limited",
    ]
    clock.now += 600
    await workday_run(committed, settings, master, pacer, llm)
    assert tenant.search.call_count == 3
    assert await linked_ids(committed) == {job_id}


async def test_a_429_retry_ends_once_the_board_is_no_longer_workday(
    committed: async_sessionmaker[AsyncSession],
    respx_mock: respx.MockRouter,
    settings: Settings,
    master: MasterResume,
) -> None:
    clock = PacerClock()
    pacer = WorkdayPacer(0, clock=clock, sleep=no_sleep)
    tenant = WorkdayTenant(respx_mock)
    [job_id] = await seed_workday_jobs(committed, WORKDAY_TITLES[:1])
    llm = scoring_llm()
    await workday_run(committed, settings, master, pacer, llm)
    async with committed() as session, session.begin():
        company = await session.scalar(select(Company).where(Company.name == "Initech"))
        assert company is not None
        company.ats_provider, company.ats_slug = AtsProvider.GREENHOUSE, "initech"

    await workday_run(committed, settings, master, pacer, llm)

    assert tenant.search.call_count == 1
    assert (await job_events(committed, job_id))[-1] == "ats_lookup_retried"
    # Over, so later runs don't consider it.
    again = await workday_run(committed, settings, master, pacer, llm)
    assert again.counts.jobs_considered == 0
