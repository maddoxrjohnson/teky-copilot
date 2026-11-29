import json
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic
from typing import Any

import httpx
import pytest
import respx
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import selectinload

from teky.ats.discovery import ats_board, on_ats_host
from teky.config import Settings
from teky.db.models import FeedCursor, Job, JobSourceRecord
from teky.domain.applications import ApplicationStatus
from teky.domain.enums import ApplicationChannel, AtsProvider, JobSource
from teky.domain.jobs import JobPosting, aggregator_link
from teky.http import create_http_client
from teky.ingest.feeds import jobicy, jobright, zapply
from teky.ingest.feeds.simplify import INTERNSHIPS, NEW_GRAD, VANSH_NEW_GRAD
from teky.llm.fake import FakeLLM, LLMCall
from teky.preferences import Discovery, ExcludedKeywords, Preferences
from teky.resume.models import load_master
from teky.services import feed_ingest
from teky.services.applying import CHROME_ONLY, NO_COMPANY_LINK
from teky.services.feed_ingest import run_feeds
from teky.services.ingestion import run_ingestion
from teky.services.jobs import upsert_job_from_source
from teky.services.listings import Listing, send_listing
from teky.services.practice import fillable
from teky.services.scoring import INTERNSHIP_NOTE, FitScore
from teky.services.title_triage import TitleTriage
from teky.services.workflow import channel_for, needs_company_link
from tests.factories import events_for
from tests.fakes import FakeQueue
from tests.resume.canned import MASTER
from tests.services.form_fakes import Harness

FIXTURES = Path(__file__).parents[1] / "fixtures/feeds/simplify"
GREENHOUSE = "https://boards-api.greenhouse.io/v1/boards"
NOW = datetime(2026, 11, 19, 12, tzinfo=UTC)
ADYEN = "https://job-boards.greenhouse.io/adyen/jobs/8068230"
GARMIN = "https://careers.garmin.com/jobs/20379?icims=1&lang=en-us"
DESCRIPTION = (
    "Adyen is hiring a full-stack developer for the team that builds its documentation site. "
    "You will write TypeScript and Python, ship small changes every day and work with "
    "technical writers on how developers find their way around the platform's APIs."
)


def prefs(*feeds: str, excluded: list[str] | None = None) -> Preferences:
    return Preferences(
        titles=["Software Engineer"],
        excluded_keywords=ExcludedKeywords(title=excluded or []),
        discovery=Discovery(feeds=list(feeds)),
    )


def listings(name: str, *companies: str) -> list[dict[str, Any]]:
    found = json.loads((FIXTURES / f"{name}.json").read_text())
    return [item for item in found if not companies or item["company_name"] in companies]


async def no_sleep(seconds: float) -> None:
    pass


def quick(settings: Settings) -> Settings:
    return settings.model_copy(
        update={
            "http_requests_per_second": 1000.0,
            "http_burst": 100,
            "feed_first_run_days": 365,
        }
    )


@pytest.fixture
async def http(settings: Settings) -> AsyncIterator[httpx.AsyncClient]:
    async with create_http_client(quick(settings), sleep=no_sleep) as client:
        yield client


def keep_all(call: LLMCall) -> dict[str, Any]:
    lines = str(call.messages[0]["content"]).splitlines()
    return {"relevant": list(range(sum(1 for line in lines if line[:1].isdigit())))}


def triage_keeps_all() -> list[Any]:
    return [keep_all] * 5


async def feeds_then_ingest(
    committed: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    settings: Settings,
    wanted: Preferences,
    llm: FakeLLM,
) -> None:
    async with committed() as session:
        results = await run_feeds(
            session, http, llm, quick(settings), wanted, now=NOW, deadline=monotonic() + 60
        )
    assert [r.error for r in results] == [None] * len(results)
    await run_ingestion(
        committed,
        None,
        http,
        llm=llm,
        queue=FakeQueue(),
        settings=quick(settings),
        prefs=wanted,
        master=load_master(MASTER),
    )


async def jobs(committed: async_sessionmaker[AsyncSession]) -> list[Job]:
    async with committed() as session:
        found = await session.scalars(
            select(Job).options(selectinload(Job.company), selectinload(Job.sources))
        )
        return list(found)


@pytest.mark.db
async def test_feed_link_to_linkedin_never_fetched(
    committed: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    respx_mock: respx.MockRouter,
    settings: Settings,
) -> None:
    respx_mock.get(NEW_GRAD.url).respond(200, json=listings("new_grad"))
    respx_mock.route().respond(404)
    llm = FakeLLM({"TitleTriage": triage_keeps_all(), "FitScore": [{"score": 0.8}] * 20})

    await feeds_then_ingest(committed, http, settings, prefs("simplify_new_grad"), llm)

    hosts = {call.request.url.host for call in respx_mock.calls}
    assert not [h for h in hosts if "linkedin" in h or h == "simplify.jobs"]
    links = {item["url"] for item in listings("new_grad")}
    fetched = {str(call.request.url) for call in respx_mock.calls}
    # Only the links on an ATS may be read, and of those only by the ATS lookup.
    off_ats = {link for link in links if not on_ats_host(link)}
    assert len(off_ats) == 8
    assert not fetched & off_ats
    by_company = {job.company.name: job for job in await jobs(committed)}
    linkedin = by_company["Example Systems"]
    assert linkedin.apply_url == "https://www.linkedin.com/jobs/view/4000000000"
    assert needs_company_link(linkedin)
    assert needs_company_link(by_company["Garmin"])
    assert needs_company_link(by_company["Vigil Labs"])
    # Nothing from a new-grad list is scored as an internship.
    assert not [c for c in llm.calls_for(FitScore) if INTERNSHIP_NOTE in str(c.messages)]


@pytest.mark.db
async def test_feed_redirect_links_never_fetched(
    committed: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    respx_mock: respx.MockRouter,
    settings: Settings,
) -> None:
    feeds = Path(__file__).parents[1] / "fixtures/feeds"
    vansh = json.loads((feeds / "vansh/new_grad.json").read_text())
    respx_mock.get(VANSH_NEW_GRAD.url).respond(200, json=vansh)
    respx_mock.get(zapply.NEW_GRAD.url).respond(
        200, text=(feeds / "zapply/new_grad.md").read_text()
    )
    respx_mock.route().respond(404)
    llm = FakeLLM({"TitleTriage": [keep_all] * 10, "FitScore": [{"score": 0.8}] * 60})

    await feeds_then_ingest(
        committed, http, settings, prefs("vansh_new_grad", "zapply_new_grad"), llm
    )

    hosts = {call.request.url.host for call in respx_mock.calls}
    assert not hosts & {"go.vansh.nyc", "zapply.jobs"}
    by_company = {job.company.name: job for job in await jobs(committed)}
    assert by_company["Adyen"].apply_url.startswith("https://go.vansh.nyc/")
    assert needs_company_link(by_company["Adyen"])
    assert needs_company_link(by_company["Boeing"])
    # A Greenhouse job named in a zapply link is on its ATS already.
    assert by_company["Truveta"].apply_url.startswith("https://job-boards.greenhouse.io/")


@pytest.mark.db
async def test_jobright_and_jobicy_links_never_fetched(
    committed: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    respx_mock: respx.MockRouter,
    settings: Settings,
) -> None:
    feeds = Path(__file__).parents[1] / "fixtures/feeds"
    respx_mock.get(jobright.BUSINESS_ANALYST.url).respond(
        200, text=(feeds / "jobright/business_analyst.md").read_text()
    )
    jobicy_page = json.loads((feeds / "jobicy/page2.json").read_text())
    respx_mock.get(url__startswith=jobicy.API).respond(200, json=jobicy_page | {"nextCursor": None})
    respx_mock.route().respond(404)
    llm = FakeLLM({"TitleTriage": [keep_all] * 10, "FitScore": [{"score": 0.8}] * 60})

    await feeds_then_ingest(
        committed, http, settings, prefs("jobright_business_analyst", "jobicy"), llm
    )

    urls = [call.request.url for call in respx_mock.calls]
    assert not [u for u in urls if u.host == "jobright.ai"]
    assert {u.path for u in urls if u.host == "jobicy.com"} == {"/api/jobs"}
    found = await jobs(committed)
    # Two of jobright's rows are one job, listed once as hybrid and once as remote.
    assert len(found) == 13
    assert all(needs_company_link(job) for job in found)


def mock_adyen_board(respx_mock: respx.MockRouter) -> None:
    respx_mock.get(url__regex=r"/robots\.txt$").respond(404)
    respx_mock.get(f"{GREENHOUSE}/adyen").respond(200, json={"name": "Adyen"})
    listing = {
        "id": 8068230,
        "title": "Junior Full-Stack Developer - Docs Experience Engineering Team",
        "location": {"name": "Chicago, IL"},
        "content": f"&lt;p&gt;{DESCRIPTION}&lt;/p&gt;",
        "absolute_url": ADYEN,
        "updated_at": "2026-11-18T09:00:00-05:00",
    }
    respx_mock.get(f"{GREENHOUSE}/adyen/jobs").respond(200, json={"jobs": [listing]})
    respx_mock.route().respond(404)


@pytest.mark.db
async def test_feed_job_resolved_to_ats_gets_watched(
    committed: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    respx_mock: respx.MockRouter,
    settings: Settings,
) -> None:
    respx_mock.get(NEW_GRAD.url).respond(200, json=listings("new_grad", "Adyen"))
    mock_adyen_board(respx_mock)
    llm = FakeLLM({"TitleTriage": triage_keeps_all(), "FitScore": [{"score": 0.8}]})

    await feeds_then_ingest(committed, http, settings, prefs("simplify_new_grad"), llm)

    (job,) = await jobs(committed)
    assert (job.ats_provider, job.ats_job_id) == (AtsProvider.GREENHOUSE, "8068230")
    assert job.apply_url == ADYEN
    assert job.fit_score == 0.8
    assert (job.company.ats_provider, job.company.ats_slug) == (AtsProvider.GREENHOUSE, "adyen")
    assert (job.company.watched, job.company.watch_source) == (True, "feed")
    assert not needs_company_link(job)


@pytest.mark.db
async def test_intern_titles_reach_the_scorer_as_internships(
    committed: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    respx_mock: respx.MockRouter,
    settings: Settings,
) -> None:
    respx_mock.get(INTERNSHIPS.url).respond(200, json=listings("internships", "Truveta"))
    respx_mock.route().respond(404)
    llm = FakeLLM({"TitleTriage": [keep_all], "FitScore": [{"score": 0.8}]})
    # His titles are full-time roles, and he may even rule interns out by title.
    wanted = prefs("simplify_internships", excluded=["intern", "senior"])

    await feeds_then_ingest(committed, http, settings, wanted, llm)

    (asked,) = llm.calls_for(TitleTriage)
    # Triage judges the kind of work; the list already says these are internships.
    assert "Software Engineer" in str(asked.messages[0]["content"])
    assert "Intern" not in str(asked.messages[0]["content"])
    (job,) = await jobs(committed)
    assert job.title == "Software Engineer Intern"
    assert job.fit_score == 0.8
    (scored,) = llm.calls_for(FitScore)
    assert INTERNSHIP_NOTE in str(scored.messages[0]["content"])
    # The note sits outside the posting, which is a stranger's text.
    assert str(scored.messages[0]["content"]).index("</untrusted>") < str(
        scored.messages[0]["content"]
    ).index(INTERNSHIP_NOTE)


@pytest.mark.db
async def test_failed_feed_records_error_and_others_run(
    committed: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    respx_mock: respx.MockRouter,
    settings: Settings,
) -> None:
    respx_mock.get(NEW_GRAD.url).respond(500)
    respx_mock.get(INTERNSHIPS.url).respond(
        200, json=listings("internships", "Truveta"), headers={"ETag": '"v1"'}
    )
    respx_mock.route().respond(404)
    llm = FakeLLM({"TitleTriage": [keep_all]})
    wanted = prefs("nonsense", "simplify_new_grad", "simplify_internships")

    async with committed() as session:
        results = await run_feeds(
            session, http, llm, quick(settings), wanted, now=NOW, deadline=monotonic() + 60
        )

    assert [(r.name, r.new) for r in results] == [
        ("nonsense", 0),
        ("simplify_new_grad", 0),
        ("simplify_internships", 1),
    ]
    assert results[0].error == "no such feed"
    assert results[1].error is not None
    assert "500" in results[1].error
    assert results[2].error is None
    async with committed() as session:
        cursors = {row.name: row for row in await session.scalars(select(FeedCursor))}
    assert set(cursors) == {"simplify_new_grad", "simplify_internships"}
    failed = cursors["simplify_new_grad"]
    assert (failed.failures, failed.cursor, failed.last_run_at) == (1, {}, NOW)
    assert failed.error == results[1].error
    ok = cursors["simplify_internships"]
    assert (ok.failures, ok.error) == (0, None)
    assert ok.cursor == {"etag": '"v1"', "seen_through": 1795043288, "turned_down": []}


@pytest.mark.db
async def test_a_second_run_takes_only_what_is_new(
    committed: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    respx_mock: respx.MockRouter,
    settings: Settings,
) -> None:
    route = respx_mock.get(INTERNSHIPS.url)
    route.side_effect = [
        httpx.Response(200, json=listings("internships", "Truveta"), headers={"ETag": '"v1"'}),
        httpx.Response(304),
    ]
    respx_mock.route().respond(404)
    llm = FakeLLM({"TitleTriage": [keep_all]})
    wanted = prefs("simplify_internships")

    for _ in range(2):
        async with committed() as session:
            await run_feeds(
                session, http, llm, quick(settings), wanted, now=NOW, deadline=monotonic() + 60
            )

    assert route.calls.last.request.headers["If-None-Match"] == '"v1"'
    assert len(llm.calls_for(TitleTriage)) == 1
    assert len(await jobs(committed)) == 1


@pytest.mark.db
async def test_no_feeds_unless_listed(
    committed: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    respx_mock: respx.MockRouter,
    settings: Settings,
) -> None:
    async with committed() as session:
        results = await run_feeds(
            session, http, FakeLLM(), quick(settings), prefs(), now=NOW, deadline=monotonic() + 60
        )

    assert results == []
    assert not respx_mock.calls


def test_a_feed_link_off_an_ats_needs_the_company_link() -> None:
    feed = [JobSourceRecord(source=JobSource.AGGREGATOR, url=GARMIN, raw={"via": "feed"})]
    assert needs_company_link(Job(apply_url=GARMIN, ats_job_id=None, sources=feed))
    on_ats = [JobSourceRecord(source=JobSource.AGGREGATOR, url=ADYEN, raw={"via": "feed"})]
    assert not needs_company_link(Job(apply_url=ADYEN, ats_job_id=None, sources=on_ats))
    assert not needs_company_link(Job(apply_url=GARMIN, ats_job_id="20379", sources=feed))
    # The same link from anywhere else is the company's own page.
    assert not needs_company_link(Job(apply_url=GARMIN, ats_job_id=None))
    simplify = "https://simplify.jobs/p/4712ce89-b48c-4c1c-9db2-5b03917f8bb2"
    assert needs_company_link(Job(apply_url=simplify, ats_job_id=None))


@pytest.mark.db
async def test_a_board_poll_replaces_a_feed_link_off_an_ats(db: AsyncSession) -> None:
    common = {"company_name": "Garmin", "title": "Test Software Engineer 1 - Aviation"}
    job = await upsert_job_from_source(
        db,
        JobPosting(
            **common,
            apply_url=GARMIN,
            source=JobSource.AGGREGATOR,
            external_id="simplify_new_grad:2e4cef90",
            url=GARMIN,
            raw={"via": "feed", "feed": "simplify_new_grad"},
        ),
    )
    ats = "https://careers-garmin.icims.com/jobs/20379/job"
    await upsert_job_from_source(
        db,
        JobPosting(
            **common,
            apply_url=ats,
            source=JobSource.ICIMS,
            external_id="20379",
            url=ats,
            ats_provider=AtsProvider.ICIMS,
            ats_job_id="20379",
        ),
    )

    assert (job.apply_url, job.ats_job_id) == (ats, "20379")


@pytest.mark.db
async def test_prepare_refuses_job_without_company_link(harness: Harness) -> None:
    app = await harness.application()
    job = await harness.db.get_one(Job, app.job_id)
    job.apply_url = GARMIN
    harness.db.add(
        JobSourceRecord(
            job_id=job.id,
            source=JobSource.AGGREGATOR,
            external_id="simplify_new_grad:2e4cef90",
            url=GARMIN,
            raw={"via": "feed", "feed": "simplify_new_grad", "link": GARMIN},
        )
    )
    await harness.db.flush()

    assert await harness.prepare(app) is None

    assert app.status is ApplicationStatus.NEEDS_HUMAN
    assert app.failure_reason == NO_COMPANY_LINK
    assert harness.adapter.opened == []
    assert harness.browser.workspaces == []


def test_the_fixture_has_a_listing_on_a_blocked_board() -> None:
    # Without one, the never-fetched test above would pass for nothing.
    assert any("linkedin.com" in item["url"] for item in listings("new_grad"))


ACUITY = "https://careers.acuityinc.com/job/Decatur-Intern-Electrical-Engineer-GA-30035/1451786900/"


@pytest.mark.db
async def test_prepare_fills_a_linked_feed_job_on_the_employers_host(harness: Harness) -> None:
    # A SuccessFactors site is on the employer's own host, so only the link to it says it's real.
    app = await harness.application()
    job = await harness.db.get_one(Job, app.job_id)
    job.apply_url = ACUITY
    job.ats_provider = AtsProvider.SUCCESSFACTORS
    job.ats_job_id = "1451786900"
    harness.db.add(
        JobSourceRecord(
            job_id=job.id,
            source=JobSource.AGGREGATOR,
            external_id="simplify_internships:9ced479e",
            url=ACUITY,
            raw={"via": "feed", "feed": "simplify_internships", "internship": True},
        )
    )
    await harness.db.flush()

    assert await harness.prepare(app) is not None

    assert app.failure_reason != NO_COMPANY_LINK
    assert harness.adapter.opened == [ACUITY]


AMAZON = "https://amazon.jobs/en/jobs/10607764/software-development-engineer-robotics-2027"


def test_a_feed_link_off_an_ats_is_left_to_the_user() -> None:
    amazon = AMAZON
    feed = [JobSourceRecord(source=JobSource.AGGREGATOR, url=amazon, raw={"via": "feed"})]
    unlinked = Job(apply_url=amazon, ats_job_id=None, sources=feed)
    assert channel_for(unlinked) is ApplicationChannel.COPILOT
    assert not fillable(unlinked)
    linked = Job(apply_url=amazon, ats_job_id="10607764", sources=list(feed))
    assert channel_for(linked) is ApplicationChannel.ATS
    listed = [JobSourceRecord(source=JobSource.AGGREGATOR, url=ADYEN, raw={"via": "feed"})]
    on_ats = Job(apply_url=ADYEN, ats_job_id=None, sources=listed)
    assert channel_for(on_ats) is ApplicationChannel.ATS
    # The same link from an alert is the company's own page, as before.
    assert channel_for(Job(apply_url=amazon, ats_job_id=None)) is ApplicationChannel.ATS


SMARTRECRUITERS = "https://jobs.smartrecruiters.com/AcmeWidgets/744000099887766"


def test_a_smartrecruiters_job_goes_to_the_copilot() -> None:
    job = Job(
        apply_url=SMARTRECRUITERS,
        ats_provider=AtsProvider.SMARTRECRUITERS,
        ats_job_id="744000099887766",
    )
    assert channel_for(job) is ApplicationChannel.COPILOT
    # It still links to a form; practice skips SmartRecruiters as a system it can't fill.
    assert fillable(job)
    elsewhere = Job(
        apply_url="https://job-boards.greenhouse.io/acme/jobs/4411",
        ats_provider=AtsProvider.GREENHOUSE,
        ats_job_id="4411",
    )
    assert channel_for(elsewhere) is ApplicationChannel.ATS


@pytest.mark.db
async def test_prepare_hands_a_smartrecruiters_application_to_the_copilot_without_opening_it(
    harness: Harness,
) -> None:
    app = await harness.application()
    job = await harness.db.get_one(Job, app.job_id)
    job.apply_url = SMARTRECRUITERS
    await harness.db.flush()

    assert await harness.prepare(app) is None

    assert app.channel is ApplicationChannel.COPILOT
    assert app.status is ApplicationStatus.PENDING_REVIEW
    assert harness.adapter.opened == []
    assert harness.browser.workspaces == []
    changed = [
        e.payload for e in await events_for(harness.db, app.id) if e.kind == "channel_changed"
    ]
    assert changed == [{"from": "ats", "to": "copilot"}]


@pytest.mark.db
@pytest.mark.parametrize(
    "status", [ApplicationStatus.NEEDS_HUMAN, ApplicationStatus.PENDING_REVIEW]
)
async def test_prepare_never_reopens_a_smartrecruiters_form_already_reviewed(
    harness: Harness, status: ApplicationStatus
) -> None:
    app = await harness.application(status=status)
    job = await harness.db.get_one(Job, app.job_id)
    job.apply_url = SMARTRECRUITERS
    await harness.db.flush()

    assert await harness.prepare(app) is None

    assert app.status is ApplicationStatus.NEEDS_HUMAN
    assert app.channel is ApplicationChannel.ATS
    assert app.failure_reason == CHROME_ONLY
    assert harness.adapter.opened == []
    assert harness.browser.workspaces == []


@pytest.mark.db
async def test_prepare_fills_a_feed_job_once_the_extension_sends_its_apply_page(
    harness: Harness, http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    app = await harness.application()
    app.channel = ApplicationChannel.COPILOT
    job = await harness.db.get_one(Job, app.job_id)
    job.apply_url = AMAZON
    harness.db.add(
        JobSourceRecord(
            job_id=job.id,
            source=JobSource.AGGREGATOR,
            external_id="simplify_new_grad:7f3a21c4",
            url=AMAZON,
            raw={"via": "feed", "feed": "simplify_new_grad", "link": AMAZON},
        )
    )
    await harness.db.flush()
    page = "https://account.amazon.jobs/en-US/applicant/jobs/10607764/apply"

    await send_listing(
        harness.db,
        http,
        Listing(url=page, title="Backend Engineer", company="Acme", job_id=job.id),
        pairing_id=uuid.uuid4(),
    )
    await harness.db.flush()

    assert (job.apply_url, app.channel) == (page, ApplicationChannel.ATS)
    assert await harness.prepare(app) is not None
    assert app.failure_reason != NO_COMPANY_LINK
    assert harness.adapter.opened == [page]


@pytest.mark.db
async def test_a_feed_sighting_keeps_an_alert_jobs_own_careers_page(db: AsyncSession) -> None:
    page = "https://careers.vigil-labs.com/openings/backend-engineer"
    common = {"company_name": "Vigil Labs", "title": "Backend Engineer", "location": "Austin, TX"}
    job = await upsert_job_from_source(
        db,
        JobPosting(
            **common,
            apply_url=page,
            source=JobSource.MANUAL,
            external_id="vigil-backend",
            url=page,
        ),
    )
    link = f"{page}?utm_source=Simplify&ref=Simplify"
    seen = await upsert_job_from_source(
        db,
        JobPosting(
            **common,
            apply_url=link,
            source=JobSource.AGGREGATOR,
            external_id="simplify_new_grad:5be09d12",
            url=link,
            raw={"via": "feed", "feed": "simplify_new_grad", "link": link},
        ),
    )
    await db.refresh(job, ["sources"])

    assert seen.id == job.id
    assert JobSource.AGGREGATOR in job.platforms
    assert job.apply_url == page
    assert not needs_company_link(job)
    assert channel_for(job) is ApplicationChannel.ATS


def test_only_simplify_jobs_itself_is_an_aggregator() -> None:
    assert aggregator_link("https://simplify.jobs/p/4712ce89")
    assert not aggregator_link("https://simplify.wd1.myworkdayjobs.com/External/job/1")
    assert not aggregator_link("https://careers.simplify.com/jobs/1")


def test_the_lists_redirect_hosts_are_aggregators() -> None:
    assert aggregator_link("https://go.vansh.nyc/1CI")
    assert aggregator_link("https://zapply.jobs/l/d/workday-boeing-external-careers-JR1?s=gh")
    assert not aggregator_link("https://jobs.lever.co/zapply/1")


def test_a_board_named_in_a_links_query_is_not_its_own() -> None:
    sneaky = "https://jobs.lever.co/acme/1?ref=https://boards.greenhouse.io/other"
    assert ats_board(sneaky) == (AtsProvider.LEVER, "acme")
    assert ats_board("https://evil.example/boards.greenhouse.io/other") is None
    assert ats_board(GARMIN) is None


@pytest.mark.db
async def test_a_feed_pins_only_the_board_its_link_is_on(
    committed: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    respx_mock: respx.MockRouter,
    settings: Settings,
) -> None:
    listing = listings("new_grad", "Zoox")[0] | {
        "url": "https://jobs.lever.co/zoox/1?ref=https://boards.greenhouse.io/other"
    }
    respx_mock.get(NEW_GRAD.url).respond(200, json=[listing])
    respx_mock.get(f"{GREENHOUSE}/other").respond(200, json={"name": "Other"})
    respx_mock.route().respond(404)
    llm = FakeLLM({"TitleTriage": [keep_all]})

    async with committed() as session:
        (result,) = await run_feeds(
            session,
            http,
            llm,
            quick(settings),
            prefs("simplify_new_grad"),
            now=NOW,
            deadline=monotonic() + 60,
        )

    (job,) = await jobs(committed)
    assert job.company.ats_slug != "other"
    assert not [c for c in respx_mock.calls if c.request.url.path.endswith("/boards/other")]
    assert result.error is None
    assert [c for c in respx_mock.calls if c.request.url.host == "api.lever.co"]


@pytest.mark.db
async def test_a_posting_that_fails_is_skipped_and_the_feed_moves_on(
    committed: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    respx_mock: respx.MockRouter,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    respx_mock.get(INTERNSHIPS.url).respond(
        200, json=listings("internships", "Truveta", "Google"), headers={"ETag": '"v1"'}
    )
    respx_mock.route().respond(404)
    real = feed_ingest.upsert_job_from_source

    async def broken_for_google(session: AsyncSession, posting: JobPosting) -> Job:
        if posting.company_name == "Google":
            await session.execute(text("select 1/0"))
        return await real(session, posting)

    monkeypatch.setattr(feed_ingest, "upsert_job_from_source", broken_for_google)
    llm = FakeLLM({"TitleTriage": [keep_all]})

    async with committed() as session:
        (result,) = await run_feeds(
            session,
            http,
            llm,
            quick(settings),
            prefs("simplify_internships"),
            now=NOW,
            deadline=monotonic() + 60,
        )

    assert (result.new, result.error) == (1, None)
    assert [job.company.name for job in await jobs(committed)] == ["Truveta"]
    async with committed() as session:
        row = await session.get_one(FeedCursor, "simplify_internships")
    assert row.cursor["etag"] == '"v1"'


@pytest.mark.db
async def test_no_transaction_is_open_while_a_board_is_checked(
    committed: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    respx_mock: respx.MockRouter,
    settings: Settings,
) -> None:
    respx_mock.get(NEW_GRAD.url).respond(200, json=listings("new_grad", "Adyen"))
    open_during_probe: list[bool] = []
    session = committed()

    def probe(request: httpx.Request) -> httpx.Response:
        open_during_probe.append(session.in_transaction())
        return httpx.Response(200, json={"name": "Adyen"})

    respx_mock.get(f"{GREENHOUSE}/adyen").mock(side_effect=probe)
    respx_mock.route().respond(404)
    llm = FakeLLM({"TitleTriage": [keep_all]})

    async with session:
        await run_feeds(
            session,
            http,
            llm,
            quick(settings),
            prefs("simplify_new_grad"),
            now=NOW,
            deadline=monotonic() + 60,
        )

    assert open_during_probe == [False]
    (job,) = await jobs(committed)
    assert (job.company.ats_provider, job.company.ats_slug) == (AtsProvider.GREENHOUSE, "adyen")


@pytest.mark.db
async def test_titles_triage_turned_down_are_not_asked_about_again(
    committed: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    respx_mock: respx.MockRouter,
    settings: Settings,
) -> None:
    truveta = listings("internships", "Truveta")
    route = respx_mock.get(INTERNSHIPS.url)
    # The file changed between runs, but not this listing.
    route.side_effect = [
        httpx.Response(200, json=truveta, headers={"ETag": '"v1"'}),
        httpx.Response(200, json=truveta, headers={"ETag": '"v2"'}),
    ]
    respx_mock.route().respond(404)
    llm = FakeLLM({"TitleTriage": [{"relevant": []}, keep_all]})

    for _ in range(2):
        async with committed() as session:
            await run_feeds(
                session,
                http,
                llm,
                quick(settings),
                prefs("simplify_internships"),
                now=NOW,
                deadline=monotonic() + 60,
            )

    assert len(llm.calls_for(TitleTriage)) == 1
    assert await jobs(committed) == []
