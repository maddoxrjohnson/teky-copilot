import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
from pydantic import SecretStr
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import selectinload

from teky.config import Settings
from teky.db.models import Application, Company, Job
from teky.domain.enums import AtsProvider
from teky.http import WorkdayPacer, create_http_client
from teky.llm.fake import FakeLLM
from teky.network.brave import BRAVE_URL
from teky.services import practice_ingest
from teky.services.company_lists import ListedFirm
from teky.services.practice import QUINN_POOL
from tests.conftest import no_sleep
from tests.fakes import a_budget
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
MANAGER_LISTING = ACME_LISTING | {
    "id": 9103,
    "title": "Warehouse Manager",
    "absolute_url": "https://boards.greenhouse.io/acme/jobs/9103",
}
ACME_GREENHOUSE = ListedFirm("Acme", AtsProvider.GREENHOUSE, "acme")
WD_ACME = ListedFirm("Acme", AtsProvider.WORKDAY, "acme|wd5|External")
WD_BETA = ListedFirm("Beta", AtsProvider.WORKDAY, "beta|wd5|External")
WD_API = "https://acme.wd5.myworkdayjobs.com/wday/cxs/acme/External"
WD_BETA_API = "https://beta.wd5.myworkdayjobs.com/wday/cxs/beta/External"
SMARTRECRUITERS = "https://api.smartrecruiters.com/v1/companies"
BA_JOB = adzuna_job(
    id="4851235502",
    title="Business Analyst",
    redirect_url="https://www.adzuna.com/land/ad/4851235502?se=abc&v=1",
)


@pytest.fixture(autouse=True)
def no_partner_boards(monkeypatch: pytest.MonkeyPatch) -> None:
    # The real partner boards would be fetched otherwise; the board pass has its own tests.
    ingest = practice_ingest.ingest

    async def quiet(*args: Any, partners: Any = (), **kwargs: Any) -> Any:
        return await ingest(*args, partners=partners, **kwargs)

    monkeypatch.setattr(practice_ingest, "ingest", quiet)


def adzuna(request: httpx.Request) -> httpx.Response:
    data_analyst = request.url.params["what"] == "Data Analyst"
    return httpx.Response(200, json=adzuna_page(adzuna_job() if data_analyst else BA_JOB))


def only_data_analyst(request: httpx.Request) -> httpx.Response:
    found = request.url.params["what"] == "Data Analyst"
    return httpx.Response(200, json=adzuna_page(*([adzuna_job()] if found else [])))


def only_business_analyst(request: httpx.Request) -> httpx.Response:
    found = request.url.params["what"] != "Data Analyst"
    return httpx.Response(200, json=adzuna_page(*([BA_JOB] if found else [])))


def seed_planner_at_beta(respx_mock: respx.MockRouter) -> respx.Route:
    # Two known boards, so the second lookup has to fetch its own and is not answered free.
    planner = ACME_LISTING | {
        "id": 9201,
        "title": "Planner",
        "absolute_url": "https://boards.greenhouse.io/beta/jobs/9201",
    }
    return respx_mock.get(f"{GREENHOUSE}/beta/jobs").respond(200, json={"jobs": [planner]})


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
    respx_mock.get(API).mock(side_effect=only_business_analyst)
    seed_planner_at_beta(respx_mock)
    mock_acme_board(respx_mock, [ACME_LISTING, BA_LISTING])
    async with committed() as session, session.begin():
        session.add_all([on_greenhouse("acme"), unfillable_job(on_greenhouse("beta"), "Planner")])
    capped = with_key(settings).model_copy(update={"practice_link_lookups_per_run": 1})

    got = await practice_ingest.ingest(
        committed, http, FakeLLM(), capped, PREFS, now=datetime.now(UTC)
    )

    # The Quinn-type job came in last, so a cap in arrival order would never reach it.
    assert (got.candidates, got.linked, got.skipped) == (2, 1, 1)
    async with committed() as session:
        linked = {j.title: j.ats_job_id for j in await session.scalars(select(Job))}
    assert linked == {"Business Analyst": "9102", "Planner": None}


async def test_a_job_the_cap_left_out_is_looked_up_next_run(
    committed: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    respx_mock: respx.MockRouter,
    settings: Settings,
) -> None:
    respx_mock.get(API).mock(side_effect=only_business_analyst)
    seed_planner_at_beta(respx_mock)
    mock_acme_board(respx_mock, [ACME_LISTING, BA_LISTING])
    async with committed() as session, session.begin():
        session.add_all([on_greenhouse("acme"), unfillable_job(on_greenhouse("beta"), "Planner")])
    capped = with_key(settings).model_copy(update={"practice_link_lookups_per_run": 1})

    for _ in range(2):
        await practice_ingest.ingest(
            committed, http, FakeLLM(), capped, PREFS, now=datetime.now(UTC)
        )

    async with committed() as session:
        linked = {j.title: j.ats_job_id for j in await session.scalars(select(Job))}
    assert linked == {"Business Analyst": "9102", "Planner": "9201"}


async def test_a_lookup_its_board_already_answered_this_run_takes_no_turn(
    committed: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    respx_mock: respx.MockRouter,
    settings: Settings,
) -> None:
    respx_mock.get(API).respond(200, json=adzuna_page())
    board = respx_mock.get(f"{GREENHOUSE}/acme/jobs").respond(
        200, json={"jobs": [ACME_LISTING, BA_LISTING, MANAGER_LISTING]}
    )
    respx_mock.get(url__regex=r"/robots\.txt$").respond(404)
    respx_mock.route().respond(404)
    async with committed() as session, session.begin():
        acme = on_greenhouse("acme")
        session.add_all(
            unfillable_job(acme, t)
            for t in ("Data Analyst", "Business Analyst", "Warehouse Manager")
        )
    capped = with_key(settings).model_copy(update={"practice_link_lookups_per_run": 1})

    got = await practice_ingest.ingest(
        committed, http, FakeLLM(), capped, PREFS, now=datetime.now(UTC)
    )

    assert board.call_count == 1
    assert (got.candidates, got.linked, got.skipped) == (3, 3, 0)


async def test_a_match_that_needs_a_description_still_takes_a_turn(
    committed: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    respx_mock: respx.MockRouter,
    settings: Settings,
) -> None:
    respx_mock.get(API).respond(200, json=adzuna_page())
    titles = ("Data Analyst", "Business Analyst", "Warehouse Manager")
    respx_mock.get(url__regex=r"/robots\.txt$").respond(404)
    respx_mock.get(f"{SMARTRECRUITERS}/acme/postings", params={"limit": "100"}).respond(
        200,
        json={
            "totalFound": 3,
            "content": [{"id": str(n), "name": t} for n, t in enumerate(titles, 1)],
        },
    )
    details = respx_mock.get(url__regex=rf"{SMARTRECRUITERS}/acme/postings/\d$").respond(
        200, json={"jobAd": {"sections": {}}}
    )
    respx_mock.route().respond(404)
    async with committed() as session, session.begin():
        acme = Company(
            name="Acme",
            normalized_name="acme",
            ats_provider=AtsProvider.SMARTRECRUITERS,
            ats_slug="acme",
        )
        session.add_all(unfillable_job(acme, t) for t in titles)
    capped = with_key(settings).model_copy(update={"practice_link_lookups_per_run": 2})

    got = await practice_ingest.ingest(
        committed, http, FakeLLM(), capped, PREFS, now=datetime.now(UTC)
    )

    # The first lookup lists the board and the second only fetches a detail page, but
    # that is still a request, so it takes the second turn and the third job waits.
    assert details.call_count == 2
    assert (got.candidates, got.linked, got.skipped) == (3, 2, 1)


async def test_a_lookup_its_board_answered_with_no_match_takes_no_turn(
    committed: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    respx_mock: respx.MockRouter,
    settings: Settings,
) -> None:
    respx_mock.get(API).respond(200, json=adzuna_page())
    respx_mock.get(url__regex=r"/robots\.txt$").respond(404)
    respx_mock.get(f"{SMARTRECRUITERS}/acme/postings", params={"limit": "100"}).respond(
        200, json={"totalFound": 1, "content": [{"id": "1", "name": "Data Analyst"}]}
    )
    details = respx_mock.get(url__regex=rf"{SMARTRECRUITERS}/acme/postings/\d$").respond(
        200, json={"jobAd": {"sections": {}}}
    )
    respx_mock.route().respond(404)
    async with committed() as session, session.begin():
        acme = Company(
            name="Acme",
            normalized_name="acme",
            ats_provider=AtsProvider.SMARTRECRUITERS,
            ats_slug="acme",
        )
        session.add_all(
            [
                unfillable_job(acme, "Data Analyst", hours_ago=2),
                unfillable_job(acme, "Warehouse Manager", hours_ago=1),
            ]
        )
    capped = with_key(settings).model_copy(update={"practice_link_lookups_per_run": 1})

    got = await practice_ingest.ingest(
        committed, http, FakeLLM(), capped, PREFS, now=datetime.now(UTC)
    )

    # Only a match needs its detail page, and the board lists none for the second job.
    assert details.call_count == 1
    assert (got.candidates, got.linked, got.skipped) == (2, 1, 0)


async def test_a_free_lookup_before_the_cap_leaves_its_turn_for_another_board(
    committed: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    respx_mock: respx.MockRouter,
    settings: Settings,
) -> None:
    respx_mock.get(API).respond(200, json=adzuna_page())
    beta = seed_planner_at_beta(respx_mock)
    mock_acme_board(respx_mock, [ACME_LISTING, BA_LISTING])
    async with committed() as session, session.begin():
        acme = on_greenhouse("acme")
        session.add_all(
            [
                unfillable_job(acme, "Data Analyst", hours_ago=3),
                unfillable_job(acme, "Business Analyst", hours_ago=2),
                unfillable_job(on_greenhouse("beta"), "Planner", hours_ago=1),
            ]
        )
    capped = with_key(settings).model_copy(update={"practice_link_lookups_per_run": 2})

    got = await practice_ingest.ingest(
        committed, http, FakeLLM(), capped, PREFS, now=datetime.now(UTC)
    )

    assert beta.called
    assert (got.candidates, got.linked, got.skipped) == (3, 3, 0)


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


async def test_a_second_run_on_a_spent_search_budget_sends_no_probes_for_a_company_deferred_before(
    committed: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    respx_mock: respx.MockRouter,
    settings: Settings,
) -> None:
    brave = respx_mock.get(BRAVE_URL).respond(200, json={"web": {"results": []}})
    respx_mock.get(url__regex=r"/robots\.txt$").respond(404)
    respx_mock.route().respond(404)
    async with committed() as session, session.begin():
        session.add(unfillable_job(Company(name="Initech", normalized_name="initech"), "Planner"))
    keyed = with_key(settings).model_copy(
        update={"practice_link_lookups_per_run": 1, "brave_api_key": SecretStr("brave")}
    )
    budget = a_budget(per_day=1)
    await budget.take("day")
    now = datetime.now(UTC)

    # The first run sends the free probes, which is what the later ones must not repeat.
    await practice_ingest._link(committed, http, keyed, now=now, budget=budget)
    assert len(respx_mock.calls) > 0
    sent = len(respx_mock.calls)

    for _ in range(2):
        got = await practice_ingest._link(committed, http, keyed, now=now, budget=budget)
        assert got == (1, 0, 1)
    assert len(respx_mock.calls) == sent
    assert not brave.called
    async with committed() as session:
        company = await session.scalar(select(Company))
    assert company is not None
    assert company.ats_checked_at is None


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


async def test_jobs_at_busy_companies_past_the_web_search_budget_take_turns_first(
    committed: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    respx_mock: respx.MockRouter,
    settings: Settings,
) -> None:
    respx_mock.get(API).respond(200, json=adzuna_page())
    respx_mock.route().respond(404)
    async with committed() as session, session.begin():
        lone = Company(name="Lone Co", normalized_name="lone co")
        busy = Company(name="Busy Co", normalized_name="busy co")
        mid = Company(name="Mid Co", normalized_name="mid co")
        new = Company(name="New Co", normalized_name="new co")
        session.add(unfillable_job(lone, "Clerk", hours_ago=9))
        session.add(unfillable_job(new, "Courier", hours_ago=3))
        for title, hours in (("Planner", 3), ("Scheduler", 2), ("Analyst", 1)):
            session.add(unfillable_job(busy, title, hours_ago=hours))
        for title, hours in (("Buyer", 5), ("Auditor", 4)):
            session.add(unfillable_job(mid, title, hours_ago=hours))
    capped = with_key(settings).model_copy(
        update={"practice_link_lookups_per_run": 2, "ats_web_searches_per_run": 1}
    )

    got = await practice_ingest.ingest(
        committed, http, FakeLLM(), capped, PREFS, now=datetime.now(UTC), budget=a_budget()
    )

    async with committed() as session:
        checked = {
            c.name: c.ats_checked_at is not None for c in await session.scalars(select(Company))
        }
    assert checked == {"Busy Co": True, "Mid Co": True, "Lone Co": False, "New Co": False}
    assert got.skipped >= 1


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


async def test_own_board_jobs_keep_their_turn_ahead_of_name_variant_companies(
    committed: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    respx_mock: respx.MockRouter,
    settings: Settings,
) -> None:
    respx_mock.get(API).respond(200, json=adzuna_page())
    quiet = respx_mock.get(f"{GREENHOUSE}/quiet/jobs").respond(200, json={"jobs": []})
    loud = respx_mock.get(f"{GREENHOUSE}/loud/jobs").respond(200, json={"jobs": []})
    respx_mock.route().respond(404)
    async with committed() as session, session.begin():
        board = on_greenhouse("quiet")
        board.name = "Quiet Labs"
        session.add(board)
        variant = Company(name="Quiet Labs Careers", normalized_name="quiet labs careers")
        session.add(unfillable_job(variant, "Planner", hours_ago=1))
        session.add(unfillable_job(variant, "Scheduler", hours_ago=2))
        loud_co = on_greenhouse("loud")
        session.add(loud_co)
        session.add(unfillable_job(loud_co, "Clerk", hours_ago=5))
    capped = settings.model_copy(
        update={"practice_link_lookups_per_run": 1, "ats_web_searches_per_run": 0}
    )

    await practice_ingest.ingest(committed, http, FakeLLM(), capped, PREFS, now=datetime.now(UTC))

    assert loud.called
    assert not quiet.called


def wd_titles(titles: list[str]) -> list[dict[str, Any]]:
    return [
        {"title": title, "externalPath": f"/job/Remote/R{n}", "postedOn": "Posted Today"}
        for n, title in enumerate(titles)
    ]


def wd_search(
    respx_mock: respx.MockRouter, api: str, found: list[dict[str, Any]], *, total: int
) -> respx.Route:
    respx_mock.get(url__regex=rf"{api}/job/.*").respond(
        200, json={"jobPostingInfo": {"jobDescription": "<p>Work on the numbers.</p>"}}
    )
    return respx_mock.post(f"{api}/jobs").respond(200, json={"total": total, "jobPostings": found})


def paced_http(settings: Settings, tmp_path: Path) -> httpx.AsyncClient:
    fast = settings.model_copy(update={"http_requests_per_second": 1000.0, "http_burst": 100})
    pacer = WorkdayPacer(0, path=tmp_path / "workday.json", sleep=no_sleep)
    return create_http_client(fast, pacer=pacer, sleep=no_sleep)


async def test_quinn_board_pass_tags_matching_titles_from_a_partner_board(
    committed: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    respx_mock: respx.MockRouter,
    settings: Settings,
) -> None:
    mock_acme_board(respx_mock, [BA_LISTING, MANAGER_LISTING])

    got = await practice_ingest.ingest(
        committed,
        http,
        FakeLLM(),
        settings,
        PREFS,
        now=datetime.now(UTC),
        partners=[ACME_GREENHOUSE],
    )

    assert got.boards == {"boards": 1, "new": 1, "workday_skipped": 0}
    async with committed() as session:
        jobs = list(await session.scalars(select(Job).options(selectinload(Job.sources))))
    assert [j.title for j in jobs] == ["Business Analyst"]
    (source,) = jobs[0].sources
    assert (source.raw["via"], source.raw["practice_pool"]) == ("board_poll", QUINN_POOL)
    assert (jobs[0].ats_job_id, jobs[0].fit_score) == ("9102", None)


async def test_quinn_board_pass_skips_jobs_already_stored_and_caps_new_ones(
    committed: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    respx_mock: respx.MockRouter,
    settings: Settings,
) -> None:
    second = BA_LISTING | {
        "id": 9104,
        "absolute_url": "https://boards.greenhouse.io/acme/jobs/9104",
    }
    mock_acme_board(respx_mock, [BA_LISTING, second])
    capped = settings.model_copy(update={"board_max_new_per_poll": 1})
    run = {"now": datetime.now(UTC), "partners": [ACME_GREENHOUSE]}

    first = await practice_ingest.ingest(committed, http, FakeLLM(), capped, PREFS, **run)
    again = await practice_ingest.ingest(committed, http, FakeLLM(), capped, PREFS, **run)

    assert (first.boards["new"], again.boards["new"]) == (1, 1)
    async with committed() as session:
        ids = set(await session.scalars(select(Job.ats_job_id)))
    assert ids == {"9102", "9104"}


async def test_quinn_board_pass_skips_workday_without_a_shared_pace_file(
    committed: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    respx_mock: respx.MockRouter,
    settings: Settings,
) -> None:
    search = wd_search(respx_mock, WD_API, wd_titles(["Business Analyst"]), total=1)

    got = await practice_ingest.ingest(
        committed, http, FakeLLM(), settings, PREFS, now=datetime.now(UTC), partners=[WD_ACME]
    )

    assert not search.called
    assert got.boards == {"boards": 0, "new": 0, "workday_skipped": 1}


async def test_quinn_board_pass_caps_workday_at_two_one_page_searches_and_five_details(
    committed: async_sessionmaker[AsyncSession],
    respx_mock: respx.MockRouter,
    settings: Settings,
    tmp_path: Path,
) -> None:
    titles = [f"Business Analyst {n}" for n in range(8)] + ["Forklift Operator"]
    search = wd_search(respx_mock, WD_API, wd_titles(titles), total=100)

    async with paced_http(settings, tmp_path) as http:
        got = await practice_ingest.ingest(
            committed, http, FakeLLM(), settings, PREFS, now=datetime.now(UTC), partners=[WD_ACME]
        )

    searched = [json.loads(c.request.content) for c in search.calls]
    assert [(q["searchText"], q["offset"]) for q in searched] == [
        ("Business Analyst", 0),
        ("Implementation Consultant", 0),
    ]
    details = [c for c in respx_mock.calls if c.request.method == "GET"]
    assert len(details) == 5
    assert got.boards == {"boards": 1, "new": 5, "workday_skipped": 0}


class SleepingClock:
    """A clock the pacer's sleep moves forward, so a recorded wait also ends its cooldown."""

    def __init__(self) -> None:
        self.now = 1_000_000.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def timed_http(settings: Settings, tmp_path: Path, clock: SleepingClock) -> httpx.AsyncClient:
    fast = settings.model_copy(update={"http_requests_per_second": 1000.0, "http_burst": 100})
    pacer = WorkdayPacer(0, path=tmp_path / "workday.json", clock=clock, sleep=clock.sleep)
    return create_http_client(fast, pacer=pacer, sleep=no_sleep)


def wd_search_refusing(
    respx_mock: respx.MockRouter,
    api: str,
    titles: list[str],
    *,
    refusals: int,
    retry_after: str | None = None,
) -> respx.Route:
    """Workday searches that answer 429 the first `refusals` times and the listing after."""
    answers = {"sent": 0}
    headers = {"Retry-After": retry_after} if retry_after else {}

    def answer(request: httpx.Request) -> httpx.Response:
        answers["sent"] += 1
        if answers["sent"] <= refusals:
            return httpx.Response(429, headers=headers)
        return httpx.Response(200, json={"total": len(titles), "jobPostings": wd_titles(titles)})

    respx_mock.get(url__regex=rf"{api}/job/.*").respond(
        200, json={"jobPostingInfo": {"jobDescription": "<p>Work on the numbers.</p>"}}
    )
    return respx_mock.post(f"{api}/jobs").mock(side_effect=answer)


async def seed_workday_company(
    committed: async_sessionmaker[AsyncSession], titles: list[str]
) -> None:
    async with committed() as session, session.begin():
        company = Company(
            name="Acme",
            normalized_name="acme",
            ats_provider=AtsProvider.WORKDAY,
            ats_slug="acme|wd5|External",
        )
        session.add_all(
            unfillable_job(company, title, hours_ago=n + 1) for n, title in enumerate(titles)
        )


async def test_link_retries_a_workday_board_the_pacer_refused_later_in_the_same_run(
    committed: async_sessionmaker[AsyncSession],
    respx_mock: respx.MockRouter,
    settings: Settings,
    tmp_path: Path,
) -> None:
    titles = ["Data Analyst", "Business Analyst"]
    search = wd_search_refusing(respx_mock, WD_API, titles, refusals=1)
    await seed_workday_company(committed, titles)
    clock = SleepingClock()

    async with timed_http(settings, tmp_path, clock) as http:
        got = await practice_ingest.ingest(
            committed, http, FakeLLM(), settings, PREFS, now=datetime.now(UTC)
        )

    async with committed() as session:
        linked = {j.title: j.ats_job_id for j in await session.scalars(select(Job))}
    assert len(linked) == 2
    assert all(linked.values())
    assert (got.candidates, got.linked) == (2, 2)
    (waited,) = clock.sleeps
    assert 60 <= waited <= 120
    # The refused one and one search per title; the other job's first try sent nothing.
    assert search.call_count == len(titles) + 1


async def test_link_stops_retrying_at_the_third_strike(
    committed: async_sessionmaker[AsyncSession],
    respx_mock: respx.MockRouter,
    settings: Settings,
    tmp_path: Path,
) -> None:
    titles = ["Data Analyst", "Business Analyst", "Planner"]
    search = wd_search_refusing(respx_mock, WD_API, titles, refusals=100)
    await seed_workday_company(committed, titles)
    clock = SleepingClock()

    async with timed_http(settings, tmp_path, clock) as http:
        got = await practice_ingest.ingest(
            committed, http, FakeLLM(), settings, PREFS, now=datetime.now(UTC)
        )

    # The first try, then a retry after each of the first two cooldowns; the third 429 ends it.
    assert search.call_count == 3
    assert clock.sleeps == [60.0, 120.0]
    assert got.linked == 0


async def test_link_does_not_wait_out_a_long_retry_after(
    committed: async_sessionmaker[AsyncSession],
    respx_mock: respx.MockRouter,
    settings: Settings,
    tmp_path: Path,
) -> None:
    titles = ["Data Analyst", "Business Analyst"]
    search = wd_search_refusing(respx_mock, WD_API, titles, refusals=1, retry_after="600")
    await seed_workday_company(committed, titles)
    clock = SleepingClock()

    async with timed_http(settings, tmp_path, clock) as http:
        got = await practice_ingest.ingest(
            committed, http, FakeLLM(), settings, PREFS, now=datetime.now(UTC)
        )

    assert (search.call_count, clock.sleeps, got.linked) == (1, [], 0)


async def test_a_short_workday_429_waits_then_reads_the_other_workday_boards(
    committed: async_sessionmaker[AsyncSession],
    respx_mock: respx.MockRouter,
    settings: Settings,
    tmp_path: Path,
) -> None:
    limited = respx_mock.post(f"{WD_API}/jobs").respond(429)
    beta = wd_search(respx_mock, WD_BETA_API, wd_titles(["Business Analyst"]), total=1)
    clock = SleepingClock()

    async with timed_http(settings, tmp_path, clock) as http:
        got = await practice_ingest.ingest(
            committed,
            http,
            FakeLLM(),
            settings,
            PREFS,
            now=datetime.now(UTC),
            partners=[WD_ACME, WD_BETA],
        )

    assert limited.call_count == 1
    # Both of its queries, after one wait.
    assert beta.call_count == 2
    (waited,) = clock.sleeps
    assert 60 <= waited <= 120
    assert got.boards == {"boards": 1, "new": 1, "workday_skipped": 0}


async def test_the_board_pass_waits_no_longer_than_its_time_left(
    committed: async_sessionmaker[AsyncSession],
    respx_mock: respx.MockRouter,
    settings: Settings,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    limited = respx_mock.post(f"{WD_API}/jobs").respond(429)
    beta = wd_search(respx_mock, WD_BETA_API, wd_titles(["Business Analyst"]), total=1)
    clock = SleepingClock()
    # The pass's clock stands still with 30 s left, less than the 60 s cooldown.
    monkeypatch.setattr("teky.services.practice_ingest.monotonic", lambda: 0.0)
    monkeypatch.setattr(practice_ingest, "BOARDS_SECONDS", 30)

    async with timed_http(settings, tmp_path, clock) as http:
        got = await practice_ingest.ingest(
            committed,
            http,
            FakeLLM(),
            settings,
            PREFS,
            now=datetime.now(UTC),
            partners=[WD_ACME, WD_BETA],
        )

    assert (limited.call_count, beta.call_count, clock.sleeps) == (1, 0, [])
    assert got.boards["workday_skipped"] == 1


async def test_a_long_workday_cooldown_still_skips_the_other_workday_boards(
    committed: async_sessionmaker[AsyncSession],
    respx_mock: respx.MockRouter,
    settings: Settings,
    tmp_path: Path,
) -> None:
    limited = respx_mock.post(f"{WD_API}/jobs").respond(429, headers={"Retry-After": "600"})
    beta = wd_search(respx_mock, WD_BETA_API, wd_titles(["Business Analyst"]), total=1)
    clock = SleepingClock()

    async with timed_http(settings, tmp_path, clock) as http:
        got = await practice_ingest.ingest(
            committed,
            http,
            FakeLLM(),
            settings,
            PREFS,
            now=datetime.now(UTC),
            partners=[WD_ACME, WD_BETA],
        )

    assert limited.call_count == 1
    assert not beta.called
    assert clock.sleeps == []
    assert got.boards["new"] == 0
    assert got.boards["workday_skipped"] == 1


async def test_a_failing_partner_board_does_not_stop_the_next_one(
    committed: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    respx_mock: respx.MockRouter,
    settings: Settings,
) -> None:
    mock_acme_board(respx_mock, [BA_LISTING])
    broken = ListedFirm("Broken", AtsProvider.GREENHOUSE, "broken")
    respx_mock.get(f"{GREENHOUSE}/broken/jobs").respond(500)

    got = await practice_ingest.ingest(
        committed,
        http,
        FakeLLM(),
        settings,
        PREFS,
        now=datetime.now(UTC),
        partners=[broken, ACME_GREENHOUSE],
    )

    assert got.boards["new"] == 1
