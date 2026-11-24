from datetime import UTC, datetime, timedelta

import httpx
import pytest
import respx
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import selectinload

from teky.config import Settings
from teky.db.models import Application, Company, Job
from teky.domain.enums import AtsProvider
from teky.llm.fake import FakeLLM
from teky.services import practice_ingest
from teky.services.practice import QUINN_POOL
from tests.ingest.test_adzuna import (
    ACME_LISTING,
    API,
    GREENHOUSE,
    PREFS,
    adzuna_job,
    adzuna_page,
    mock_acme_board,
    with_key,
)

pytestmark = pytest.mark.db

BA_LISTING = ACME_LISTING | {
    "id": 9102,
    "title": "Business Analyst",
    "absolute_url": "https://boards.greenhouse.io/acme/jobs/9102",
}
BA_JOB = adzuna_job(
    id="4851235502",
    title="Business Analyst",
    redirect_url="https://www.adzuna.com/land/ad/4851235502?se=abc&v=1",
)


def adzuna(request: httpx.Request) -> httpx.Response:
    data_analyst = request.url.params["what"] == "Data Analyst"
    return httpx.Response(200, json=adzuna_page(adzuna_job() if data_analyst else BA_JOB))


def only_data_analyst(request: httpx.Request) -> httpx.Response:
    found = request.url.params["what"] == "Data Analyst"
    return httpx.Response(200, json=adzuna_page(*([adzuna_job()] if found else [])))


def unfillable_job(company: Company, title: str, *, hours_ago: int = 1) -> Job:
    return Job(
        company=company,
        title=title,
        apply_url=f"https://www.adzuna.com/land/ad/{company.normalized_name}-{title}",
        dedupe_key=f"{company.normalized_name}-{title}",
        created_at=datetime.now(UTC) - timedelta(hours=hours_ago),
        sources=[],
    )


def on_greenhouse(slug: str) -> Company:
    return Company(
        name=slug.title(),
        normalized_name=slug,
        ats_provider=AtsProvider.GREENHOUSE,
        ats_slug=slug,
    )


async def test_quinn_type_jobs_are_tagged_and_every_new_job_is_linked_but_never_scored(
    committed: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    respx_mock: respx.MockRouter,
    settings: Settings,
) -> None:
    respx_mock.get(API).mock(side_effect=adzuna)
    mock_acme_board(respx_mock, [ACME_LISTING, BA_LISTING])

    got = await practice_ingest.ingest(
        committed, http, FakeLLM(), with_key(settings), PREFS, now=datetime.now(UTC)
    )

    assert got.quinn["queries"] == len(practice_ingest.QUINN_TYPE_TITLES)
    assert (got.candidates, got.linked) == (2, 2)
    async with committed() as session:
        jobs = {
            j.title: j
            for j in await session.scalars(select(Job).options(selectinload(Job.sources)))
        }
        applications = await session.scalar(select(func.count()).select_from(Application))
    ba, analyst = jobs["Business Analyst"], jobs["Data Analyst"]
    assert [s.raw.get("practice_pool") for s in ba.sources] == [QUINN_POOL]
    assert [s.raw.get("practice_pool") for s in analyst.sources] == [None]
    # The Quinn-type title is outside Maddox's preferences and still gets its form.
    assert (ba.ats_job_id, analyst.ats_job_id) == ("9102", "9101")
    assert (ba.fit_score, analyst.fit_score) == (None, None)
    assert applications == 0


async def test_without_an_adzuna_key_only_the_job_lists_are_read(
    committed: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    respx_mock: respx.MockRouter,
    settings: Settings,
) -> None:
    keyless = settings.model_copy(update={"adzuna_app_id": None})

    got = await practice_ingest.ingest(
        committed, http, FakeLLM(), keyless, PREFS, now=datetime.now(UTC)
    )

    assert (got.adzuna, got.quinn, got.candidates) == ({}, {}, 0)
    assert not respx_mock.calls


async def test_lookups_stop_at_the_cap_with_quinn_type_jobs_taking_turns_first(
    committed: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    respx_mock: respx.MockRouter,
    settings: Settings,
) -> None:
    respx_mock.get(API).mock(side_effect=adzuna)
    mock_acme_board(respx_mock, [ACME_LISTING, BA_LISTING])
    capped = with_key(settings).model_copy(update={"practice_link_lookups_per_run": 1})

    got = await practice_ingest.ingest(
        committed, http, FakeLLM(), capped, PREFS, now=datetime.now(UTC)
    )

    # The Quinn-type job came in last, so a cap in arrival order would never reach it.
    assert (got.candidates, got.linked, got.skipped) == (2, 1, 1)
    async with committed() as session:
        linked = {j.title: j.ats_job_id for j in await session.scalars(select(Job))}
    assert linked == {"Business Analyst": "9102", "Data Analyst": None}


async def test_a_job_the_cap_left_out_is_looked_up_next_run(
    committed: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    respx_mock: respx.MockRouter,
    settings: Settings,
) -> None:
    respx_mock.get(API).mock(side_effect=adzuna)
    mock_acme_board(respx_mock, [ACME_LISTING, BA_LISTING])
    capped = with_key(settings).model_copy(update={"practice_link_lookups_per_run": 1})

    for _ in range(2):
        await practice_ingest.ingest(
            committed, http, FakeLLM(), capped, PREFS, now=datetime.now(UTC)
        )

    async with committed() as session:
        linked = {j.title: j.ats_job_id for j in await session.scalars(select(Job))}
    assert linked == {"Business Analyst": "9102", "Data Analyst": "9101"}


async def test_a_job_at_a_company_with_no_board_takes_no_lookup_turn(
    committed: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    respx_mock: respx.MockRouter,
    settings: Settings,
) -> None:
    respx_mock.get(API).mock(side_effect=only_data_analyst)
    mock_acme_board(respx_mock, [ACME_LISTING])
    async with committed() as session, session.begin():
        session.add(
            Job(
                company=Company(
                    name="Nobody Inc",
                    normalized_name="nobody inc",
                    ats_checked_at=datetime.now(UTC),
                ),
                title="Planner",
                apply_url="https://www.adzuna.com/land/ad/1",
                dedupe_key="nobody-inc-planner",
                sources=[],
            )
        )
    capped = with_key(settings).model_copy(update={"practice_link_lookups_per_run": 1})

    got = await practice_ingest.ingest(
        committed, http, FakeLLM(), capped, PREFS, now=datetime.now(UTC)
    )

    assert (got.candidates, got.linked, got.skipped) == (1, 1, 0)
    async with committed() as session:
        linked = {j.title: j.ats_job_id for j in await session.scalars(select(Job))}
    assert linked == {"Planner": None, "Data Analyst": "9101"}


async def test_jobs_at_a_board_that_failed_this_run_take_no_lookup_turn(
    committed: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    respx_mock: respx.MockRouter,
    settings: Settings,
) -> None:
    respx_mock.get(API).mock(side_effect=only_data_analyst)
    # Before the Acme board, whose catch-all would answer it.
    broken = respx_mock.get(url__startswith=f"{GREENHOUSE}/broken").respond(500)
    mock_acme_board(respx_mock, [ACME_LISTING])
    async with committed() as session, session.begin():
        company = on_greenhouse("broken")
        session.add_all(unfillable_job(company, t) for t in ("Planner", "Buyer", "Clerk"))
    capped = with_key(settings).model_copy(update={"practice_link_lookups_per_run": 2})

    got = await practice_ingest.ingest(
        committed, http, FakeLLM(), capped, PREFS, now=datetime.now(UTC)
    )

    # The first broken job sends the request; the others there would send nothing.
    assert broken.called
    assert (got.candidates, got.linked, got.skipped) == (4, 1, 0)
    async with committed() as session:
        linked = {j.title: j.ats_job_id for j in await session.scalars(select(Job))}
    assert linked["Data Analyst"] == "9101"


async def test_a_job_its_board_has_no_listing_for_is_not_looked_up_again(
    committed: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    respx_mock: respx.MockRouter,
    settings: Settings,
) -> None:
    respx_mock.get(API).mock(side_effect=only_data_analyst)
    quiet = respx_mock.get(f"{GREENHOUSE}/quiet/jobs").respond(200, json={"jobs": []})
    mock_acme_board(respx_mock, [ACME_LISTING])
    async with committed() as session, session.begin():
        session.add(unfillable_job(on_greenhouse("quiet"), "Planner"))

    for _ in range(2):
        await practice_ingest.ingest(
            committed, http, FakeLLM(), with_key(settings), PREFS, now=datetime.now(UTC)
        )

    assert quiet.call_count == 1


async def test_a_job_at_a_known_board_is_looked_up_before_one_needing_discovery(
    committed: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    respx_mock: respx.MockRouter,
    settings: Settings,
) -> None:
    respx_mock.get(API).respond(200, json=adzuna_page())
    quiet = respx_mock.get(f"{GREENHOUSE}/quiet/jobs").respond(200, json={"jobs": []})
    async with committed() as session, session.begin():
        fresh = Company(name="Fresh Co", normalized_name="fresh co")
        session.add(unfillable_job(fresh, "Planner", hours_ago=2))
        session.add(unfillable_job(on_greenhouse("quiet"), "Planner", hours_ago=1))
    capped = with_key(settings).model_copy(update={"practice_link_lookups_per_run": 1})

    got = await practice_ingest.ingest(
        committed, http, FakeLLM(), capped, PREFS, now=datetime.now(UTC)
    )

    assert quiet.called
    assert (got.candidates, got.linked, got.skipped) == (2, 0, 1)


async def test_jobs_at_the_busiest_unlinked_company_take_lookup_turns_first(
    committed: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    respx_mock: respx.MockRouter,
    settings: Settings,
) -> None:
    respx_mock.get(API).respond(200, json=adzuna_page())
    respx_mock.route().respond(404)
    async with committed() as session, session.begin():
        fresh = Company(name="Fresh Co", normalized_name="fresh co")
        busy = Company(name="Busy Co", normalized_name="busy co")
        session.add(unfillable_job(fresh, "Planner", hours_ago=5))
        session.add(unfillable_job(busy, "Planner", hours_ago=2))
        session.add(unfillable_job(busy, "Scheduler", hours_ago=1))
    capped = with_key(settings).model_copy(update={"practice_link_lookups_per_run": 1})

    await practice_ingest.ingest(committed, http, FakeLLM(), capped, PREFS, now=datetime.now(UTC))

    async with committed() as session:
        checked = {
            c.name: c.ats_checked_at is not None for c in await session.scalars(select(Company))
        }
    assert checked == {"Busy Co": True, "Fresh Co": False}


async def test_a_job_at_a_name_variant_of_a_known_board_is_looked_up(
    committed: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    respx_mock: respx.MockRouter,
    settings: Settings,
) -> None:
    respx_mock.get(API).respond(200, json=adzuna_page())
    quiet = respx_mock.get(f"{GREENHOUSE}/quiet/jobs").respond(200, json={"jobs": []})
    async with committed() as session, session.begin():
        board = on_greenhouse("quiet")
        board.name = "Quiet Labs"
        session.add(board)
        variant = Company(
            name="Quiet Labs Careers",
            normalized_name="quiet labs careers",
            ats_checked_at=datetime.now(UTC),
        )
        session.add(unfillable_job(variant, "Planner"))

    got = await practice_ingest.ingest(
        committed, http, FakeLLM(), with_key(settings), PREFS, now=datetime.now(UTC)
    )

    assert quiet.call_count == 1
    assert got.candidates == 1
