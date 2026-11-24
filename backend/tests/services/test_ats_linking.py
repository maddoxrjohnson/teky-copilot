from datetime import UTC, datetime

import httpx
import pytest
import respx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import selectinload

from teky.config import Settings
from teky.db.models import Company, Event, Job
from teky.domain.enums import AtsProvider
from teky.services.ats_linking import JOB_WITH_SOURCES, AtsLinker
from tests.ats.conftest import fixture, taleo_page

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
