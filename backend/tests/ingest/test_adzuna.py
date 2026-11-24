from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
import respx
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import selectinload

from teky.config import Settings
from teky.db.models import Application, Company, Job
from teky.domain.enums import AtsProvider, JobSource
from teky.http import create_http_client
from teky.ingest import adzuna
from teky.llm.fake import FakeLLM
from teky.preferences import Preferences
from teky.resume.models import load_master
from teky.services.ingestion import run_ingestion
from teky.services.jobs import upsert_company
from teky.services.workflow import company_page, needs_company_link
from tests.fakes import FakeQueue
from tests.resume.canned import MASTER

API = "https://api.adzuna.com/v1/api/jobs/us/search/1"
GREENHOUSE = "https://boards-api.greenhouse.io/v1/boards"
DESCRIPTION = (
    "Acme is hiring a Data Analyst to turn sales and operations data into weekly reports. "
    "You will write SQL, build dashboards and explain what the numbers mean to the people "
    "who run the warehouse floor. Training is provided and the team works on site."
)
PREFS = Preferences(titles=["Data Analyst"], locations=["Springfield, IL"], remote_ok=False)


# Written from Adzuna's documented search response (developer.adzuna.com, "Search"), not a
# captured reply: results carry company, location and category objects, a short HTML snippet
# as the description, and a redirect_url on Adzuna's own site.
def adzuna_job(**overrides: Any) -> dict[str, Any]:
    job = {
        "__CLASS__": "Adzuna::API::Response::Job",
        "id": "4851235501",
        "adref": "eyJhbGciOiJIUzI1NiJ9.eyJzIjoiYWJjIn0.c2lnbmVk",
        "title": "<strong>Data</strong> <strong>Analyst</strong>",
        "description": "Acme is hiring a Data Analyst to turn sales and operations data &amp; "
        "more into weekly reports…",
        "created": "2026-11-07T14:02:11Z",
        "redirect_url": "https://www.adzuna.com/land/ad/4851235501?se=abc&utm_medium=api&v=1",
        "company": {"__CLASS__": "Adzuna::API::Response::Company", "display_name": "Acme"},
        "location": {
            "__CLASS__": "Adzuna::API::Response::Location",
            "display_name": "Springfield, Sangamon County",
            "area": ["US", "Illinois", "Sangamon County", "Springfield"],
        },
        "category": {
            "__CLASS__": "Adzuna::API::Response::Category",
            "label": "Accounting & Finance Jobs",
            "tag": "accounting-finance-jobs",
        },
        "salary_min": 52000,
        "salary_max": 61000,
        "salary_is_predicted": "0",
        "contract_time": "full_time",
        "latitude": 39.7817,
        "longitude": -89.6501,
    }
    return job | overrides


def adzuna_page(*jobs: dict[str, Any]) -> dict[str, Any]:
    return {
        "__CLASS__": "Adzuna::API::Response::JobSearchResults",
        "count": len(jobs),
        "mean": 56500,
        "results": list(jobs),
    }


def with_key(settings: Settings) -> Settings:
    return settings.model_copy(
        update={
            "adzuna_app_id": "app-id",
            "adzuna_app_key": SecretStr("app-key"),
            "http_requests_per_second": 1000.0,
            "http_burst": 100,
        }
    )


async def no_sleep(seconds: float) -> None:
    pass


@pytest.fixture
async def http(settings: Settings) -> AsyncIterator[httpx.AsyncClient]:
    async with create_http_client(with_key(settings), sleep=no_sleep) as client:
        yield client


def mock_acme_board(respx_mock: respx.MockRouter, jobs: list[dict[str, Any]]) -> None:
    respx_mock.get(url__regex=r"/robots\.txt$").respond(404)
    respx_mock.get(f"{GREENHOUSE}/acme").respond(200, json={"name": "Acme"})
    respx_mock.get(f"{GREENHOUSE}/acme/jobs").respond(200, json={"jobs": jobs})
    respx_mock.get(url__startswith="https://api.smartrecruiters.com/").respond(
        200, json={"totalFound": 0, "content": []}
    )
    respx_mock.route().respond(404)


ACME_LISTING = {
    "id": 9101,
    "title": "Data Analyst",
    "location": {"name": "Springfield, IL"},
    "content": f"&lt;p&gt;{DESCRIPTION}&lt;/p&gt;",
    "absolute_url": "https://boards.greenhouse.io/acme/jobs/9101",
    "updated_at": "2026-11-07T09:00:00-05:00",
}


def test_queries_pair_each_title_with_each_place() -> None:
    prefs = Preferences(titles=["Data Analyst", "Buyer"], locations=["Springfield", "Peoria"])

    assert adzuna.queries(prefs, limit=10) == [
        ("Data Analyst", "Springfield"),
        ("Data Analyst", "Peoria"),
        ("Data Analyst", None),
        ("Buyer", "Springfield"),
        ("Buyer", "Peoria"),
        ("Buyer", None),
    ]
    assert adzuna.queries(prefs, limit=2) == [
        ("Data Analyst", "Springfield"),
        ("Data Analyst", "Peoria"),
    ]
    onsite = Preferences(titles=["Buyer"], locations=["Peoria"], remote_ok=False)
    assert adzuna.queries(onsite, limit=10) == [("Buyer", "Peoria")]


async def test_search_maps_results(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    route = respx_mock.get(API).respond(200, json=adzuna_page(adzuna_job()))

    [posting] = await adzuna.search(http, with_key(settings), what="Data Analyst", where="Peoria")

    params = route.calls.last.request.url.params
    assert dict(params) == {
        "app_id": "app-id",
        "app_key": "app-key",
        "what": "Data Analyst",
        "where": "Peoria",
        "max_days_old": "3",
        "results_per_page": "50",
    }
    assert posting.source is JobSource.ADZUNA
    assert posting.external_id == "4851235501"
    assert posting.company_name == "Acme"
    assert posting.title == "Data Analyst"
    assert posting.location == "Springfield, Illinois"
    assert posting.description is not None
    assert posting.description.startswith("Acme is hiring a Data Analyst")
    assert "&amp;" not in posting.description
    assert posting.apply_url == adzuna_job()["redirect_url"]
    assert posting.posted_at == datetime(2026, 11, 7, 14, 2, 11, tzinfo=UTC)
    assert posting.raw["via"] == "adzuna"


# Areas from a captured reply (11-16): country, state, county, then the town and, in a city, the
# neighbourhood. Adzuna's display_name is only the last two, so the state is lost.
@pytest.mark.parametrize(
    ("area", "display_name", "location"),
    [
        (
            ["US", "Virginia", "Richmond County", "Richmond", "Capitol"],
            "Capitol, Richmond",
            "Richmond, Virginia",
        ),
        (
            ["US", "Virginia", "Fairfax County", "Reston"],
            "Reston, Fairfax County",
            "Reston, Virginia",
        ),
        (
            ["US", "Virginia", "Alexandria City", "Trade"],
            "Trade, Alexandria City",
            "Alexandria, Virginia",
        ),
        (
            ["US", "Virginia", "Norfolk City", "Norfolk"],
            "Norfolk, Norfolk City",
            "Norfolk, Virginia",
        ),
        (
            ["US", "New York", "New York City", "Manhattan", "Grand Central"],
            "Grand Central, Manhattan",
            "New York, New York",
        ),
        (["US", "New York", "New York City"], "New York City, New York", "New York City, New York"),
        (["US", "Nevada", "Carson City"], "Carson City, Nevada", "Carson City, Nevada"),
        (["US", "Nevada", "Carson City", "Carson City"], "Carson City", "Carson City, Nevada"),
        (
            ["US", "New Jersey", "Hudson County", "Hoboken"],
            "Hoboken, Hudson County",
            "Hoboken, New Jersey",
        ),
        (
            ["US", "Virginia", "Fairfax County"],
            "Fairfax County, Virginia",
            "Fairfax County, Virginia",
        ),
        (["US", "Virginia", "", "Reston"], "Reston", "Reston"),
        (["US", 7], "Somewhere", "Somewhere"),
        (["US", "Texas"], "Texas, US", "Texas"),
        (["US"], "US", "US"),
        (None, "Springfield, Sangamon County", "Springfield, Sangamon County"),
    ],
)
def test_location_is_town_and_state(
    area: list[Any] | None, display_name: str, location: str
) -> None:
    job = adzuna_job(location={"display_name": display_name, "area": area})
    posting = adzuna._posting(job)
    assert posting is not None
    assert posting.location == location


async def test_search_skips_results_without_a_company(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    respx_mock.get(API).respond(200, json=adzuna_page(adzuna_job(company={})))

    assert await adzuna.search(http, with_key(settings), what="Buyer", where=None) == []


async def ingest_then_run(
    committed: async_sessionmaker[AsyncSession], http: httpx.AsyncClient, settings: Settings
) -> None:
    keyed = with_key(settings)
    await adzuna.ingest(committed, http, keyed, PREFS)
    await run_ingestion(
        committed,
        None,
        http,
        llm=FakeLLM({"FitScore": [{"score": 0.8, "reasons": ["fits"]}]}),
        queue=FakeQueue(),
        settings=keyed,
        prefs=PREFS,
        master=load_master(MASTER),
    )


async def acme(committed: async_sessionmaker[AsyncSession]) -> tuple[Company, Job]:
    async with committed() as session:
        job = (await session.scalars(select(Job).options(selectinload(Job.company)))).one()
        return job.company, job


@pytest.mark.db
async def test_redirect_url_never_fetched(
    committed: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    respx_mock: respx.MockRouter,
    settings: Settings,
) -> None:
    respx_mock.get(API).respond(200, json=adzuna_page(adzuna_job()))
    # Acme's board doesn't list this job, so it keeps only Adzuna's link.
    mock_acme_board(respx_mock, [])

    await ingest_then_run(committed, http, settings)

    _, job = await acme(committed)
    assert job.apply_url.startswith("https://www.adzuna.com/land/")
    hosts = {call.request.url.host for call in respx_mock.calls}
    assert "api.adzuna.com" in hosts
    assert not [h for h in hosts if "adzuna" in h and h != "api.adzuna.com"]
    assert not [c for c in respx_mock.calls if "/land/" in c.request.url.path]


@pytest.mark.db
async def test_linked_board_gets_watched(
    committed: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    respx_mock: respx.MockRouter,
    settings: Settings,
) -> None:
    respx_mock.get(API).respond(200, json=adzuna_page(adzuna_job()))
    mock_acme_board(respx_mock, [ACME_LISTING])

    await ingest_then_run(committed, http, settings)

    company, job = await acme(committed)
    assert (job.ats_provider, job.ats_job_id) == (AtsProvider.GREENHOUSE, "9101")
    assert job.apply_url == "https://boards.greenhouse.io/acme/jobs/9101"
    assert job.fit_score == 0.8
    assert (company.ats_provider, company.ats_slug) == (AtsProvider.GREENHOUSE, "acme")
    assert (company.watched, company.watch_source) == (True, "adzuna")


@pytest.mark.db
async def test_a_company_the_user_unwatched_stays_unwatched(
    committed: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    respx_mock: respx.MockRouter,
    settings: Settings,
) -> None:
    async with committed() as session, session.begin():
        company = await upsert_company(session, "Acme")
        company.watched = False
        company.watch_source = "user"
    respx_mock.get(API).respond(200, json=adzuna_page(adzuna_job()))
    mock_acme_board(respx_mock, [ACME_LISTING])

    await ingest_then_run(committed, http, settings)

    company, job = await acme(committed)
    assert job.ats_job_id == "9101"
    assert (company.watched, company.watch_source) == (False, "user")


@pytest.mark.db
async def test_a_company_watched_for_another_reason_keeps_its_reason(
    committed: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    respx_mock: respx.MockRouter,
    settings: Settings,
) -> None:
    async with committed() as session, session.begin():
        company = await upsert_company(session, "Acme")
        company.ats_provider, company.ats_slug = AtsProvider.GREENHOUSE, "acme"
        company.watched = True
        company.watch_source = "search"
    respx_mock.get(API).respond(200, json=adzuna_page(adzuna_job()))
    mock_acme_board(respx_mock, [ACME_LISTING])

    await ingest_then_run(committed, http, settings)

    company, job = await acme(committed)
    assert job.ats_job_id == "9101"
    assert (company.watched, company.watch_source) == (True, "search")


@pytest.mark.db
async def test_a_failed_query_does_not_stop_the_rest(
    committed: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    respx_mock: respx.MockRouter,
    settings: Settings,
) -> None:
    prefs = Preferences(titles=["Data Analyst", "Buyer"], remote_ok=True)
    respx_mock.get(API, params={"what": "Data Analyst"}).respond(500)
    respx_mock.get(API, params={"what": "Buyer"}).respond(
        200, json=adzuna_page(adzuna_job(title="Buyer"))
    )

    result = await adzuna.ingest(committed, http, with_key(settings), prefs)

    assert result == {"queries": 2, "failed": 1, "postings": 1}
    async with committed() as session:
        assert [j.title for j in await session.scalars(select(Job))] == ["Buyer"]


def test_queries_rotate_through_every_pair_past_the_cap() -> None:
    prefs = Preferences(titles=["Data Analyst", "Buyer", "Clerk"], locations=["Peoria"])
    every = adzuna.queries(prefs, limit=10)

    first = adzuna.queries(prefs, limit=4, run=0)
    second = adzuna.queries(prefs, limit=4, run=1)

    assert len(first) == len(second) == 4
    assert first != second
    assert set(first) | set(second) == set(every)
    # The same run always plans the same queries.
    assert adzuna.queries(prefs, limit=4, run=1) == second


def test_the_run_number_changes_every_two_hours() -> None:
    at = datetime(2026, 11, 8, 10, 23, tzinfo=UTC)
    assert adzuna.run_number(at) == adzuna.run_number(at.replace(hour=11, minute=59))
    assert adzuna.run_number(at.replace(hour=12)) == adzuna.run_number(at) + 1


@pytest.mark.db
@pytest.mark.parametrize("status", [429, 401, 403])
async def test_a_refused_key_stops_the_rest_of_the_run(
    committed: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    respx_mock: respx.MockRouter,
    settings: Settings,
    status: int,
) -> None:
    prefs = Preferences(titles=["Data Analyst", "Buyer", "Clerk"], remote_ok=True)
    route = respx_mock.get(url__startswith=API).respond(status)

    result = await adzuna.ingest(committed, http, with_key(settings), prefs)

    # The transport may retry a 429 itself, but no later query is sent.
    assert {c.request.url.params["what"] for c in route.calls} == {"Data Analyst"}
    assert result == {"queries": 3, "failed": 1, "postings": 0}


def test_an_adzuna_link_is_not_a_company_page() -> None:
    redirect = adzuna_job()["redirect_url"]
    assert not company_page(redirect)
    assert not company_page("https://adzuna.co.uk/land/ad/1")
    assert company_page("https://boards.greenhouse.io/acme/jobs/9101")
    assert needs_company_link(Job(apply_url=redirect, ats_job_id=None))
    assert not needs_company_link(Job(apply_url=redirect, ats_job_id="9101"))


@pytest.mark.db
async def test_an_unlinked_adzuna_job_is_scored_but_never_applied_to(
    committed: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    respx_mock: respx.MockRouter,
    settings: Settings,
) -> None:
    respx_mock.get(API).respond(200, json=adzuna_page(adzuna_job(description=DESCRIPTION)))
    mock_acme_board(respx_mock, [])

    await ingest_then_run(committed, http, settings)

    _, job = await acme(committed)
    assert job.ats_job_id is None
    # Adzuna gives a snippet, so the score stays provisional until the full text is fetched.
    assert (job.fit_score, job.fit_provisional) == (0.8, True)
    async with committed() as session:
        assert (await session.scalars(select(Application))).all() == []
