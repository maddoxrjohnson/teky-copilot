from datetime import UTC, datetime, timedelta

import httpx
import pytest
import respx
from pydantic import SecretStr
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import selectinload

from teky.config import Settings
from teky.db.models import Company, Event, Job
from teky.domain.enums import AtsProvider
from teky.http import WorkdayPacer, create_http_client
from teky.network.brave import BRAVE_URL
from teky.services.ats_linking import JOB_WITH_SOURCES, AtsLinker, Lookup
from teky.services.listings import ATS_SEARCH_DEFERRED
from tests.ats.conftest import fixture, taleo_page
from tests.conftest import no_sleep
from tests.fakes import a_budget

pytestmark = pytest.mark.db

THR_HOST = "https://texashealth.taleo.net"


async def test_a_taleo_board_is_read_through_one_site_per_run(
    committed: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    settings: Settings,
    respx_mock: respx.MockRouter,
) -> None:
    robots = respx_mock.get(f"{THR_HOST}/robots.txt").respond(404)
    section = respx_mock.get(f"{THR_HOST}/careersection/ex3/jobsearch.ftl")
    section.respond(200, html=taleo_page("thr-jobsearch.html"))
    respx_mock.post(f"{THR_HOST}/careersection/rest/jobboard/searchjobs").respond(
        200, json=fixture("taleo/thr-search-all.json")
    )
    detail = respx_mock.get(f"{THR_HOST}/careersection/ex3/jobdetail.ftl")
    detail.respond(200, html=taleo_page("thr-detail.html"))
    respx_mock.get("https://jobs.texashealth.example/robots.txt").respond(404)
    respx_mock.get("https://jobs.texashealth.example/").respond(
        200, html=f'<a href="{THR_HOST}/careersection/ex3/jobsearch.ftl">Search jobs</a>'
    )
    company = Company(
        name="Texas Health Resources", careers_url="https://jobs.texashealth.example/"
    )
    job = Job(
        company=company,
        title="Talent Management Systems Support Specialist - LMS",
        location="Arlington, TX",
        apply_url="https://mail.example/alert/1",
        sources=[],
    )

    lookup = await AtsLinker(committed, http=http, settings=settings).lookup(job)

    assert lookup.found == (AtsProvider.TALEO, "texashealth|ex3")
    assert lookup.match is not None
    assert lookup.match.description_text
    assert detail.call_count == 1
    # Discovery's probe, the title search and the description share one site.
    assert robots.call_count == 1
    assert section.call_count == 1


async def test_a_board_that_failed_for_one_company_is_read_again_for_the_next(
    committed: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    settings: Settings,
    respx_mock: respx.MockRouter,
) -> None:
    greenhouse = "https://boards-api.greenhouse.io/v1/boards"
    listing = {
        "jobs": [
            {
                "id": 1000,
                "title": "Software Engineer",
                "location": {"name": "Richmond, VA"},
                "absolute_url": "https://job-boards.greenhouse.io/acme/jobs/1000",
                "content": "Builds things.",
            }
        ]
    }
    respx_mock.get(f"{greenhouse}/acme").respond(200, json={"name": "Acme"})
    jobs = respx_mock.get(f"{greenhouse}/acme/jobs").mock(
        side_effect=[httpx.Response(403), httpx.Response(200, json=listing)]
    )
    respx_mock.get(url__startswith="https://api.smartrecruiters.com/").respond(
        200, json={"totalFound": 0, "content": []}
    )
    respx_mock.route().respond(404)
    holdings = Company(name="Acme Holdings", ats_provider=AtsProvider.GREENHOUSE, ats_slug="acme")
    stale = Job(
        company=holdings, title="Analyst", apply_url="https://mail.example/alert/1", sources=[]
    )
    wanted = Job(
        company=Company(name="Acme"),
        title="Software Engineer",
        location="Richmond, VA",
        apply_url="https://mail.example/alert/2",
        sources=[],
    )
    linker = AtsLinker(committed, http=http, settings=settings)

    failed = await linker.lookup(stale)
    again = await linker.lookup(
        Job(company=holdings, title="Clerk", apply_url="https://mail.example/alert/3", sources=[])
    )
    assert failed.payload is None
    assert again.payload is None
    # The broken board cost its own company one request.
    assert jobs.call_count == 1

    lookup = await linker.lookup(wanted)

    # Discovery for the next company reads the board itself instead of taking it for empty.
    assert lookup.found == (AtsProvider.GREENHOUSE, "acme")
    assert lookup.match is not None
    assert lookup.match.job_id == "1000"
    assert jobs.call_count == 2


async def test_a_board_with_no_listing_for_the_title_records_unmatched(
    committed: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    settings: Settings,
    respx_mock: respx.MockRouter,
) -> None:
    greenhouse = "https://boards-api.greenhouse.io/v1/boards"
    respx_mock.get(f"{greenhouse}/acme").respond(200, json={"name": "Acme"})
    jobs = respx_mock.get(f"{greenhouse}/acme/jobs").mock(
        side_effect=[httpx.Response(200, json={"jobs": []}), httpx.Response(500)]
    )
    respx_mock.route().respond(404)

    async def outcomes(name: str) -> list[str]:
        linker = AtsLinker(committed, http=http, settings=settings)
        async with committed() as session, session.begin():
            company = Company(
                name=name,
                normalized_name=name.lower(),
                ats_provider=AtsProvider.GREENHOUSE,
                ats_slug="acme",
            )
            job = Job(
                company=company,
                title="Planner",
                apply_url="https://www.adzuna.com/land/ad/1",
                dedupe_key=f"{name}-planner",
                sources=[],
            )
            session.add(job)
            await session.flush()
            await linker.link(session, job, await linker.lookup(job))
            events = await session.scalars(select(Event).where(Event.entity_id == job.id))
            return [e.payload["outcome"] for e in events if e.kind == "ats_resolved"]

    assert await outcomes("Acme One") == ["unmatched"]
    # A board that failed to load says nothing about the title, so the job is tried again.
    assert await outcomes("Acme Two") == []
    assert jobs.call_count == 2


async def test_a_variant_name_is_searched_on_the_known_board_of_its_company(
    committed: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    settings: Settings,
    respx_mock: respx.MockRouter,
) -> None:
    greenhouse = "https://boards-api.greenhouse.io/v1/boards"
    listing = {
        "jobs": [
            {
                "id": 1000,
                "title": "Software Engineer",
                "location": {"name": "Richmond, VA"},
                "absolute_url": "https://job-boards.greenhouse.io/acme/jobs/1000",
                "content": "Builds things.",
            }
        ]
    }
    acme = respx_mock.get(f"{greenhouse}/acme/jobs").respond(200, json=listing)
    other = respx_mock.route().respond(404)
    async with committed() as session, session.begin():
        session.add(
            Company(
                name="Acme Labs",
                normalized_name="acme labs",
                ats_provider=AtsProvider.GREENHOUSE,
                ats_slug="acme",
            )
        )
        session.add(
            Job(
                company=Company(
                    name="Acme Labs Careers",
                    normalized_name="acme labs careers",
                    ats_checked_at=datetime.now(UTC),
                ),
                title="Software Engineer",
                location="Richmond, VA",
                apply_url="https://mail.example/alert/1",
                dedupe_key="acme-labs-careers-software-engineer",
                sources=[],
            )
        )
    linker = AtsLinker(committed, http=http, settings=settings)

    async with committed() as session, session.begin():
        job = await session.scalar(
            select(Job).options(*JOB_WITH_SOURCES).where(Job.title == "Software Engineer")
        )
        assert job is not None
        lookup = await linker.lookup(job)
        await linker.link(session, job, lookup)

    async with committed() as session:
        job = await session.scalar(select(Job).options(selectinload(Job.company)))
        assert job is not None
        assert job.ats_job_id == "1000"
        assert job.company.name == "Acme Labs Careers"
        assert job.company.ats_provider is None
        assert job.company.ats_slug is None
        assert job.company.watch_source is None
    assert acme.call_count == 1
    assert not other.called


async def test_a_variant_due_for_discovery_finds_its_own_board_first(
    committed: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    settings: Settings,
    respx_mock: respx.MockRouter,
) -> None:
    greenhouse = "https://boards-api.greenhouse.io/v1/boards"
    alias = respx_mock.get(f"{greenhouse}/acme/jobs").respond(200, json={"jobs": []})
    respx_mock.get(f"{greenhouse}/acmelabs").respond(200, json={"name": "Acme Labs"})
    respx_mock.get(f"{greenhouse}/acmelabs/jobs").respond(200, json={"jobs": []})
    respx_mock.get("https://careers.acmelabs.example/").respond(
        200, html='<a href="https://job-boards.greenhouse.io/acmelabs">Open roles</a>'
    )
    respx_mock.route().respond(404)
    async with committed() as session, session.begin():
        session.add(
            Company(
                name="Acme Labs",
                normalized_name="acme labs",
                ats_provider=AtsProvider.GREENHOUSE,
                ats_slug="acme",
            )
        )
    variant = Company(
        name="Acme Labs Careers",
        normalized_name="acme labs careers",
        careers_url="https://careers.acmelabs.example/",
    )
    job = Job(
        company=variant, title="Planner", apply_url="https://mail.example/alert/1", sources=[]
    )

    lookup = await AtsLinker(committed, http=http, settings=settings).lookup(job)

    assert lookup.checked_at is not None
    assert lookup.found == (AtsProvider.GREENHOUSE, "acmelabs")
    assert not alias.called


@pytest.mark.parametrize(
    ("own", "boards"),
    [
        # Two rows are the same firm by name, so neither board can be told to be the variant's.
        (None, ["Acme Labs", "Acme Labs Jobs"]),
        # Its own board is one Teky can't read, which says it hires there, not on the alias's.
        (AtsProvider.OTHER, ["Acme Labs"]),
    ],
)
async def test_a_variant_without_one_alias_is_not_searched_on_another_board(
    committed: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    settings: Settings,
    respx_mock: respx.MockRouter,
    *,
    own: AtsProvider | None,
    boards: list[str],
) -> None:
    greenhouse = "https://boards-api.greenhouse.io/v1/boards"
    searched = respx_mock.get(url__regex=rf"{greenhouse}/board\d+/jobs").respond(
        200, json={"jobs": []}
    )
    async with committed() as session, session.begin():
        for index, name in enumerate(boards):
            session.add(
                Company(
                    name=name,
                    normalized_name=name.lower(),
                    ats_provider=AtsProvider.GREENHOUSE,
                    ats_slug=f"board{index}",
                )
            )
    variant = Company(
        name="Acme Labs Careers",
        ats_provider=own,
        ats_slug=own and "acme",
        ats_checked_at=datetime.now(UTC),
    )
    job = Job(
        company=variant, title="Planner", apply_url="https://mail.example/alert/1", sources=[]
    )

    lookup = await AtsLinker(committed, http=http, settings=settings).lookup(job)

    assert lookup.payload is None
    assert not searched.called


def unlinked_jobs(
    name: str, count: int, *, days_ago: float = 1, checked_days_ago: float | None = None
) -> list[Job]:
    now = datetime.now(UTC)
    company = Company(
        name=name,
        normalized_name=name.lower(),
        ats_checked_at=None if checked_days_ago is None else now - timedelta(days=checked_days_ago),
    )
    return [
        Job(
            company=company,
            title=f"Planner {n}",
            apply_url=f"https://mail.example/alert/{name}/{n}",
            dedupe_key=f"{name}-{n}",
            created_at=now - timedelta(days=days_ago, minutes=n),
            sources=[],
        )
        for n in range(count)
    ]


async def loaded(committed: async_sessionmaker[AsyncSession], name: str) -> list[Job]:
    async with committed() as session:
        return list(
            await session.scalars(
                select(Job)
                .options(*JOB_WITH_SOURCES)
                .where(Job.company.has(Company.name == name))
                .order_by(Job.title)
            )
        )


async def test_web_searches_go_to_the_company_with_the_most_unlinked_jobs_first(
    committed: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    settings: Settings,
    respx_mock: respx.MockRouter,
) -> None:
    brave = respx_mock.get(BRAVE_URL).respond(200, json={"web": {"results": []}})
    respx_mock.route().respond(404)
    async with committed() as session, session.begin():
        session.add_all([*unlinked_jobs("Small Co", 1), *unlinked_jobs("Busy Co", 3)])
    keyed = settings.model_copy(
        update={"brave_api_key": SecretStr("brave"), "ats_web_searches_per_run": 1}
    )
    linker = AtsLinker(committed, http=http, settings=keyed, budget=a_budget())
    small_job = (await loaded(committed, "Small Co"))[0]
    busy_job = (await loaded(committed, "Busy Co"))[0]

    await linker.plan_searches({small_job.company_id, busy_job.company_id}, datetime.now(UTC))
    await linker.lookup(small_job)
    await linker.lookup(busy_job)

    assert brave.call_count == 1
    assert "Busy Co" in brave.calls.last.request.url.params["q"]


async def test_jobs_the_prefilter_ruled_out_do_not_count_toward_the_search_order(
    committed: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    settings: Settings,
    respx_mock: respx.MockRouter,
) -> None:
    respx_mock.route().respond(404)
    busy = unlinked_jobs("Busy Co", 4)
    for job in busy[1:]:
        job.fit_score = 0.0
    async with committed() as session, session.begin():
        session.add_all([*busy, *unlinked_jobs("Small Co", 2)])
    keyed = settings.model_copy(
        update={"brave_api_key": SecretStr("brave"), "ats_web_searches_per_run": 1}
    )
    linker = AtsLinker(committed, http=http, settings=keyed, budget=a_budget())
    busy_id = (await loaded(committed, "Busy Co"))[0].company_id
    small_id = (await loaded(committed, "Small Co"))[0].company_id

    await linker.plan_searches({busy_id, small_id}, datetime.now(UTC))

    assert linker.search_first == [small_id]


async def test_plan_searches_keeps_the_full_busiest_ranking_past_the_search_limit(
    committed: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    settings: Settings,
    respx_mock: respx.MockRouter,
) -> None:
    respx_mock.route().respond(404)
    async with committed() as session, session.begin():
        session.add_all(
            [
                *unlinked_jobs("One Co", 1),
                *unlinked_jobs("Three Co", 3),
                *unlinked_jobs("Two Co", 2),
            ]
        )
    no_searches = settings.model_copy(update={"ats_web_searches_per_run": 0})
    linker = AtsLinker(committed, http=http, settings=no_searches)
    ids = {
        name: (await loaded(committed, name))[0].company_id
        for name in ("One Co", "Three Co", "Two Co")
    }

    await linker.plan_searches(set(ids.values()), datetime.now(UTC))

    assert linker.busiest == [ids["Three Co"], ids["Two Co"], ids["One Co"]]
    assert linker.search_first == []
    assert not respx_mock.calls


async def test_a_search_kept_for_others_goes_to_the_next_company_once_they_have_had_theirs(
    committed: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    settings: Settings,
    respx_mock: respx.MockRouter,
) -> None:
    brave = respx_mock.get(BRAVE_URL).respond(200, json={"web": {"results": []}})
    greenhouse = "https://boards-api.greenhouse.io/v1/boards"
    respx_mock.get(f"{greenhouse}/acme").respond(200, json={"name": "Acme"})
    listed = {
        "id": 1000,
        "title": "Planner 0",
        "location": {"name": "Remote"},
        "absolute_url": "https://job-boards.greenhouse.io/acme/jobs/1000",
        "content": "Plans things.",
    }
    respx_mock.get(f"{greenhouse}/acme/jobs").respond(200, json={"jobs": [listed]})
    respx_mock.route().respond(404)
    async with committed() as session, session.begin():
        session.add_all(
            [
                *unlinked_jobs("Acme", 3),
                *unlinked_jobs("Busy Co", 2),
                *unlinked_jobs("Small Co", 1),
            ]
        )
    keyed = settings.model_copy(
        update={"brave_api_key": SecretStr("brave"), "ats_web_searches_per_run": 2}
    )
    linker = AtsLinker(committed, http=http, settings=keyed, budget=a_budget())
    jobs = [(await loaded(committed, name))[0] for name in ("Acme", "Busy Co", "Small Co")]

    await linker.plan_searches({j.company_id for j in jobs}, datetime.now(UTC))
    assert "Small Co" not in {j.company.name for j in jobs if j.company_id in linker.search_first}
    for job in jobs:
        await linker.lookup(job)

    # Acme's board turned up without a search, which leaves one for a company not planned.
    queries = [c.request.url.params["q"] for c in brave.calls]
    assert len(queries) == 2
    assert "Busy Co" in queries[0]
    assert "Small Co" in queries[1]


@pytest.mark.parametrize(
    ("days_ago", "keyed", "rechecked"), [(1, True, True), (5, True, False), (1, False, False)]
)
async def test_a_busy_company_is_rechecked_after_two_days_while_it_keeps_posting(
    committed: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    settings: Settings,
    respx_mock: respx.MockRouter,
    *,
    days_ago: float,
    keyed: bool,
    rechecked: bool,
) -> None:
    respx_mock.get(BRAVE_URL).respond(200, json={"web": {"results": []}})
    respx_mock.route().respond(404)
    async with committed() as session, session.begin():
        session.add_all(unlinked_jobs("Acme Co", 1, days_ago=days_ago, checked_days_ago=3))
    # Without a key there's no search to recheck for.
    key = SecretStr("brave") if keyed else None
    linker = AtsLinker(
        committed,
        http=http,
        settings=settings.model_copy(update={"brave_api_key": key}),
        budget=a_budget(),
    )
    job = (await loaded(committed, "Acme Co"))[0]

    await linker.plan_searches({job.company_id}, datetime.now(UTC))
    lookup = await linker.lookup(job)

    assert (lookup.checked_at is not None) is rechecked


WORKDAY_SEARCH = "https://initech.wd5.myworkdayjobs.com/wday/cxs/initech/External/jobs"
WORKDAY_LINK = '<a href="https://initech.wd5.myworkdayjobs.com/en-US/External/job/X_R1">Apply</a>'


async def initech_job(committed: async_sessionmaker[AsyncSession]) -> Job:
    async with committed() as session, session.begin():
        session.add_all(unlinked_jobs("Initech", 1))
    return (await loaded(committed, "Initech"))[0]


async def test_discovery_deferred_by_workday_rate_limit_leaves_the_company_unchecked(
    committed: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    settings: Settings,
    respx_mock: respx.MockRouter,
) -> None:
    respx_mock.get(url__regex=r"/robots\.txt$").respond(404)
    respx_mock.get("https://www.initech.com/careers").respond(200, html=WORKDAY_LINK)
    respx_mock.post(WORKDAY_SEARCH).respond(429)
    respx_mock.route().respond(404)
    job = await initech_job(committed)
    linker = AtsLinker(committed, http=http, settings=settings)

    lookup = await linker.lookup(job)
    assert lookup.checked_at is None
    assert lookup.rate_limited
    async with committed() as session, session.begin():
        stored = await session.get_one(Job, job.id, options=JOB_WITH_SOURCES)
        await linker.link(session, stored, lookup)
    assert (await loaded(committed, "Initech"))[0].company.ats_checked_at is None

    # Its other jobs this run neither search again nor count as checked.
    sent = len(respx_mock.calls)
    again = await linker.lookup(job)
    assert again.checked_at is None
    assert again.rate_limited
    assert len(respx_mock.calls) == sent


@pytest.mark.parametrize("status", [None, 402, 503])
async def test_a_deferred_web_search_leaves_the_company_unchecked(
    committed: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    settings: Settings,
    respx_mock: respx.MockRouter,
    status: int | None,
) -> None:
    # Nothing else finds a board, so the web search is the last step; it is refused by an
    # empty budget (None) or fails.
    brave = respx_mock.get(BRAVE_URL).respond(status or 200, json={"web": {"results": []}})
    respx_mock.get(url__regex=r"/robots\.txt$").respond(404)
    respx_mock.route().respond(404)
    job = await initech_job(committed)
    keyed = settings.model_copy(update={"brave_api_key": SecretStr("brave")})
    budget = a_budget(per_day=1)
    if status is None:
        await budget.take("day")
    linker = AtsLinker(committed, http=http, settings=keyed, budget=budget)

    lookup = await linker.lookup(job)

    assert lookup.checked_at is None
    assert lookup.rate_limited
    assert brave.called is (status is not None)
    async with committed() as session, session.begin():
        stored = await session.get_one(Job, job.id, options=JOB_WITH_SOURCES)
        await linker.link(session, stored, lookup)
    assert (await loaded(committed, "Initech"))[0].company.ats_checked_at is None


async def test_a_retry_sends_nothing_while_the_days_searches_are_spent(
    committed: async_sessionmaker[AsyncSession],
    settings: Settings,
    respx_mock: respx.MockRouter,
) -> None:
    brave = respx_mock.get(BRAVE_URL).respond(200, json={"web": {"results": []}})
    respx_mock.get(url__regex=r"/robots\.txt$").respond(404)
    respx_mock.route().respond(404)
    job = await initech_job(committed)
    keyed = settings.model_copy(
        update={
            "brave_api_key": SecretStr("brave"),
            "http_requests_per_second": 1000.0,
            "http_burst": 100,
        }
    )
    budget = a_budget(per_day=1)
    await budget.take("day")
    pacer = WorkdayPacer(0, clock=lambda: 1_000_000.0)
    async with create_http_client(keyed, pacer=pacer, sleep=no_sleep) as client:
        linker = AtsLinker(committed, http=client, settings=keyed, budget=budget)
        await linker.plan_searches({job.company_id}, datetime.now(UTC))
        first = await linker.lookup(job)
        assert first.rate_limited
        assert first.checked_at is None

        # Each later run's retry waits for a day with a search left, sending nothing meanwhile.
        sent = len(respx_mock.calls)
        for _ in range(2):
            later = AtsLinker(committed, http=client, settings=keyed, budget=budget)
            await later.plan_searches(set(), datetime.now(UTC))
            retried = await later.lookup(job, retry=True)
            assert retried.skipped
            assert retried.checked_at is None
        assert len(respx_mock.calls) == sent
    assert not brave.called


async def lookup_and_link(
    committed: async_sessionmaker[AsyncSession], linker: AtsLinker, job: Job
) -> Lookup:
    lookup = await linker.lookup(job)
    async with committed() as session, session.begin():
        stored = await session.get_one(Job, job.id, options=JOB_WITH_SOURCES)
        await linker.link(session, stored, lookup)
    return lookup


async def test_a_company_deferred_before_is_not_probed_again_while_the_days_searches_are_spent(
    committed: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    settings: Settings,
    respx_mock: respx.MockRouter,
) -> None:
    brave = respx_mock.get(BRAVE_URL).respond(200, json={"web": {"results": []}})
    respx_mock.get(url__regex=r"/robots\.txt$").respond(404)
    respx_mock.route().respond(404)
    job = await initech_job(committed)
    keyed = settings.model_copy(update={"brave_api_key": SecretStr("brave")})
    budget = a_budget(per_day=1)
    await budget.take("day")

    # The first run has probes to send; the deferral is what it leaves behind.
    first = AtsLinker(committed, http=http, settings=keyed, budget=budget)
    await first.plan_searches({job.company_id}, datetime.now(UTC))
    assert (await lookup_and_link(committed, first, job)).rate_limited
    assert len(respx_mock.calls) > 0

    sent = len(respx_mock.calls)
    for _ in range(2):
        later = AtsLinker(committed, http=http, settings=keyed, budget=budget)
        await later.plan_searches({job.company_id}, datetime.now(UTC))
        again = await lookup_and_link(committed, later, (await loaded(committed, "Initech"))[0])
        assert again.rate_limited
        assert again.checked_at is None
        assert later.requests == 0
    assert len(respx_mock.calls) == sent
    assert not brave.called
    async with committed() as session:
        deferrals = await session.scalar(
            select(func.count()).select_from(Event).where(Event.kind == ATS_SEARCH_DEFERRED)
        )
    assert deferrals == 1


async def test_a_company_deferred_before_is_discovered_once_the_day_has_searches_again(
    committed: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    settings: Settings,
    respx_mock: respx.MockRouter,
) -> None:
    brave = respx_mock.get(BRAVE_URL).respond(200, json={"web": {"results": []}})
    respx_mock.get(url__regex=r"/robots\.txt$").respond(404)
    respx_mock.route().respond(404)
    job = await initech_job(committed)
    keyed = settings.model_copy(update={"brave_api_key": SecretStr("brave")})
    spent = a_budget(per_day=1)
    await spent.take("day")
    first = AtsLinker(committed, http=http, settings=keyed, budget=spent)
    await first.plan_searches({job.company_id}, datetime.now(UTC))
    assert (await lookup_and_link(committed, first, job)).rate_limited

    sent = len(respx_mock.calls)
    later = AtsLinker(committed, http=http, settings=keyed, budget=a_budget(per_day=5))
    await later.plan_searches({job.company_id}, datetime.now(UTC))
    again = await lookup_and_link(committed, later, (await loaded(committed, "Initech"))[0])

    assert again.checked_at is not None
    assert not again.rate_limited
    assert brave.called
    assert len(respx_mock.calls) > sent


async def test_a_company_deferred_only_by_a_workday_refusal_is_probed_again_on_a_spent_day(
    committed: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    settings: Settings,
    respx_mock: respx.MockRouter,
) -> None:
    respx_mock.get(BRAVE_URL).respond(200, json={"web": {"results": []}})
    respx_mock.get(url__regex=r"/robots\.txt$").respond(404)
    respx_mock.get("https://www.initech.com/careers").respond(200, html=WORKDAY_LINK)
    respx_mock.post(WORKDAY_SEARCH).respond(429)
    respx_mock.route().respond(404)
    job = await initech_job(committed)
    keyed = settings.model_copy(update={"brave_api_key": SecretStr("brave")})
    budget = a_budget(per_day=1)
    await budget.take("day")
    first = AtsLinker(committed, http=http, settings=keyed, budget=budget)
    await first.plan_searches({job.company_id}, datetime.now(UTC))
    assert (await lookup_and_link(committed, first, job)).rate_limited

    # The board may read fine next time, so the spent searches are no reason to skip it.
    sent = len(respx_mock.calls)
    later = AtsLinker(committed, http=http, settings=keyed, budget=budget)
    await later.plan_searches({job.company_id}, datetime.now(UTC))
    await lookup_and_link(committed, later, (await loaded(committed, "Initech"))[0])

    assert len(respx_mock.calls) > sent


async def test_a_day_with_no_share_of_searches_records_the_company_without_one(
    committed: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    settings: Settings,
    respx_mock: respx.MockRouter,
) -> None:
    # Like no key: deferring would wait for a search that never comes.
    brave = respx_mock.get(BRAVE_URL).respond(200, json={"web": {"results": []}})
    respx_mock.get(url__regex=r"/robots\.txt$").respond(404)
    respx_mock.route().respond(404)
    job = await initech_job(committed)
    keyed = settings.model_copy(update={"brave_api_key": SecretStr("brave")})
    linker = AtsLinker(committed, http=http, settings=keyed, budget=a_budget(per_day=0))
    await linker.plan_searches({job.company_id}, datetime.now(UTC))

    lookup = await linker.lookup(job)

    assert lookup.checked_at is not None
    assert not lookup.rate_limited
    assert not brave.called


async def test_no_budget_sends_no_web_search(
    committed: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    settings: Settings,
    respx_mock: respx.MockRouter,
) -> None:
    brave = respx_mock.get(BRAVE_URL).respond(200, json={"web": {"results": []}})
    respx_mock.get(url__regex=r"/robots\.txt$").respond(404)
    respx_mock.route().respond(404)
    job = await initech_job(committed)
    keyed = settings.model_copy(update={"brave_api_key": SecretStr("brave")})

    await AtsLinker(committed, http=http, settings=keyed).lookup(job)

    assert not brave.called


async def test_plan_searches_keeps_only_what_is_left_of_the_days_budget(
    committed: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    settings: Settings,
    respx_mock: respx.MockRouter,
) -> None:
    respx_mock.route().respond(404)
    async with committed() as session, session.begin():
        session.add_all([*unlinked_jobs("Busy Co", 3), *unlinked_jobs("Small Co", 1)])
    keyed = settings.model_copy(
        update={"brave_api_key": SecretStr("brave"), "ats_web_searches_per_run": 10}
    )
    linker = AtsLinker(committed, http=http, settings=keyed, budget=a_budget(per_day=1))
    ids = {n: (await loaded(committed, n))[0].company_id for n in ("Busy Co", "Small Co")}

    await linker.plan_searches(set(ids.values()), datetime.now(UTC))

    assert linker.search_first == [ids["Busy Co"]]


async def test_a_rate_limit_retry_rediscovers_a_company_without_a_board(
    committed: async_sessionmaker[AsyncSession],
    settings: Settings,
    respx_mock: respx.MockRouter,
) -> None:
    respx_mock.get(url__regex=r"/robots\.txt$").respond(404)
    respx_mock.route().respond(404)
    job = await initech_job(committed)
    clock = [1_000_000.0]
    pacer = WorkdayPacer(0, clock=lambda: clock[0])
    fast = settings.model_copy(update={"http_requests_per_second": 1000.0, "http_burst": 100})
    async with create_http_client(fast, pacer=pacer, sleep=no_sleep) as client:
        linker = AtsLinker(committed, http=client, settings=settings)
        await pacer.rate_limited("initech.wd5.myworkdayjobs.com", None)
        cooling = await linker.lookup(job, retry=True)
        assert cooling.skipped
        assert cooling.checked_at is None
        assert not respx_mock.calls

        clock[0] += 3600
        rediscovered = await linker.lookup(job, retry=True)
        assert not rediscovered.skipped
        assert rediscovered.checked_at is not None
        assert respx_mock.calls


async def test_a_retry_at_a_company_deferred_this_run_is_skipped_without_a_request(
    committed: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    settings: Settings,
    respx_mock: respx.MockRouter,
) -> None:
    respx_mock.get(url__regex=r"/robots\.txt$").respond(404)
    respx_mock.get("https://www.initech.com/careers").respond(200, html=WORKDAY_LINK)
    respx_mock.post(WORKDAY_SEARCH).respond(429)
    respx_mock.route().respond(404)
    async with committed() as session, session.begin():
        session.add_all(unlinked_jobs("Initech", 2))
    new, waiting = await loaded(committed, "Initech")
    linker = AtsLinker(committed, http=http, settings=settings)
    assert (await linker.lookup(new)).rate_limited

    sent = len(respx_mock.calls)
    retried = await linker.lookup(waiting, retry=True)
    assert retried.skipped
    assert not retried.rate_limited
    assert len(respx_mock.calls) == sent
