from datetime import UTC, datetime

import httpx
import pytest
import respx
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import selectinload

from teky.config import Settings
from teky.db.models import Application, Job
from teky.llm.fake import FakeLLM
from teky.services import practice_ingest
from teky.services.practice import QUINN_POOL
from tests.ingest.test_adzuna import (
    ACME_LISTING,
    API,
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
    assert (got.unlinked, got.linked) == (2, 2)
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

    assert (got.adzuna, got.quinn, got.unlinked) == ({}, {}, 0)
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
    assert (got.unlinked, got.linked, got.skipped) == (2, 1, 1)
    async with committed() as session:
        linked = {j.title: j.ats_job_id for j in await session.scalars(select(Job))}
    assert linked == {"Business Analyst": "9102", "Data Analyst": None}
