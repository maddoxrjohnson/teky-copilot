import re
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
import respx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from teky.config import Settings
from teky.db.models import Company, Job, JobSourceRecord
from teky.domain.applications import ApplicationStatus
from teky.domain.enums import AtsProvider, JobSource
from teky.http import create_http_client
from teky.llm.base import LLMUnavailable
from teky.llm.fake import FakeLLM, LLMCall
from teky.preferences import ExcludedKeywords, Preferences
from teky.services import board_polling
from teky.services.board_polling import PollResult, poll_board, poll_due_boards
from teky.services.jobs import upsert_company, upsert_job_from_source
from teky.services.title_triage import TitleTriage
from tests.ats.conftest import no_sleep
from tests.factories import make_application, posting

pytestmark = pytest.mark.db

NOW = datetime(2026, 11, 8, 12, tzinfo=UTC)
API = "https://boards-api.greenhouse.io/v1/boards"
PREFS = Preferences(
    titles=["Business Analyst"], excluded_keywords=ExcludedKeywords(title=["Director"])
)
FAR_OFF = float("inf")


@pytest.fixture
async def http(settings: Settings) -> AsyncIterator[httpx.AsyncClient]:
    fast = settings.model_copy(update={"http_requests_per_second": 1000.0, "http_burst": 100})
    async with create_http_client(fast, sleep=no_sleep) as client:
        yield client


def gh_job(job_id: int, title: str, *, posted: datetime | None = None) -> dict[str, Any]:
    return {
        "id": job_id,
        "title": title,
        "absolute_url": f"https://boards.greenhouse.io/acmerobotics/jobs/{job_id}",
        "location": {"name": "Remote"},
        "first_published": (posted or NOW - timedelta(days=1)).isoformat(),
        "content": "&lt;p&gt;" + "Work on the numbers behind our robots. " * 8 + "&lt;/p&gt;",
    }


def board(respx_mock: respx.MockRouter, slug: str = "acmerobotics") -> respx.Route:
    return respx_mock.get(f"{API}/{slug}/jobs")


def listed(call: LLMCall) -> dict[int, str]:
    lines = re.findall(r"^(\d+)\. (.*)$", call.messages[0]["content"], re.M)
    return {int(n): title for n, title in lines}


def pick(word: str) -> Callable[[LLMCall], TitleTriage]:
    def reply(call: LLMCall) -> TitleTriage:
        return TitleTriage(relevant=[n for n, title in listed(call).items() if word in title])

    return reply


async def watched(
    db: AsyncSession,
    name: str = "Acme Robotics",
    slug: str = "acmerobotics",
    *,
    provider: AtsProvider = AtsProvider.GREENHOUSE,
    polled_at: datetime | None = None,
    failures: int = 0,
) -> Company:
    company = await upsert_company(db, name, ats_provider=provider, ats_slug=slug)
    company.watched = True
    company.watch_source = "discovered"
    company.board_polled_at = polled_at
    company.board_poll_failures = failures
    await db.flush()
    return company


async def jobs_of(db: AsyncSession, company: Company) -> list[Job]:
    stmt = select(Job).where(Job.company_id == company.id).order_by(Job.ats_job_id)
    return list(await db.scalars(stmt, execution_options={"populate_existing": True}))


async def reload(db: AsyncSession, company: Company) -> Company:
    await db.refresh(company)
    return company


async def test_poll_inserts_only_triaged_jobs(
    db: AsyncSession, http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    company = await watched(db)
    board(respx_mock).respond(
        200,
        json={
            "jobs": [
                gh_job(1, "Business Analyst"),
                gh_job(2, "Forklift Operator"),
                gh_job(3, "Director of Analytics"),
            ]
        },
    )
    llm = FakeLLM({"TitleTriage": [pick("Analyst")]})

    result = await poll_board(db, http, llm, settings, PREFS, company, now=NOW)

    assert result == PollResult(company.id, fetched=3, triaged=2, new=1, closed=0, error=None)
    (call,) = llm.calls
    assert sorted(listed(call).values()) == ["Business Analyst", "Forklift Operator"]
    assert call.model == settings.llm_model_fast
    (job,) = await jobs_of(db, company)
    assert (job.title, job.ats_provider, job.ats_job_id) == (
        "Business Analyst",
        AtsProvider.GREENHOUSE,
        "1",
    )
    assert job.fit_score is None
    assert job.board_seen_at == NOW
    assert job.description
    assert "robots" in job.description
    source = await db.scalar(select(JobSourceRecord).where(JobSourceRecord.job_id == job.id))
    assert source is not None
    assert source.source is JobSource.GREENHOUSE
    assert source.raw["via"] == "board_poll"
    assert (company.board_polled_at, company.board_poll_failures) == (NOW, 0)


async def test_second_poll_triages_only_new_ids(
    db: AsyncSession, http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    company = await watched(db)
    route = board(respx_mock)
    first = [gh_job(1, "Business Analyst"), gh_job(2, "Forklift Operator")]
    route.respond(200, json={"jobs": first})
    llm = FakeLLM({"TitleTriage": [pick("Analyst")]})
    await poll_board(db, http, llm, settings, PREFS, company, now=NOW)

    # FakeLLM fails a call it has no reply for, so this proves nothing was asked.
    again = await poll_board(db, http, llm, settings, PREFS, company, now=NOW + timedelta(hours=6))
    assert (again.fetched, again.triaged, again.new) == (2, 0, 0)
    assert len(llm.calls) == 1

    route.respond(200, json={"jobs": [*first, gh_job(3, "Systems Analyst")]})
    llm.add(TitleTriage, pick("Analyst"))
    later = await poll_board(db, http, llm, settings, PREFS, company, now=NOW + timedelta(hours=12))

    assert list(listed(llm.calls[-1]).values()) == ["Systems Analyst"]
    assert (later.triaged, later.new) == (1, 1)


async def test_rejected_titles_are_triaged_again_when_preferences_change(
    db: AsyncSession, http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    company = await watched(db)
    board(respx_mock).respond(200, json={"jobs": [gh_job(2, "Forklift Operator")]})
    llm = FakeLLM({"TitleTriage": [TitleTriage(relevant=[]), pick("Forklift")]})
    await poll_board(db, http, llm, settings, PREFS, company, now=NOW)

    warehouse = Preferences(titles=["Warehouse Associate"])
    result = await poll_board(db, http, llm, settings, warehouse, company, now=NOW)

    assert len(llm.calls) == 2
    assert result.new == 1


async def test_poll_caps_new_jobs(
    db: AsyncSession, http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    company = await watched(db)
    listing = [
        gh_job(n, f"Business Analyst {n}", posted=NOW - timedelta(days=60 - n)) for n in range(60)
    ]
    board(respx_mock).respond(200, json={"jobs": listing})
    llm = FakeLLM({"TitleTriage": [pick("Analyst"), pick("Analyst")]})

    first = await poll_board(db, http, llm, settings, PREFS, company, now=NOW)

    assert (first.triaged, first.new) == (60, 50)
    inserted = {int(j.ats_job_id or "") for j in await jobs_of(db, company)}
    assert inserted == set(range(10, 60))

    second = await poll_board(db, http, llm, settings, PREFS, company, now=NOW)

    assert (second.triaged, second.new) == (10, 10)
    assert len(await jobs_of(db, company)) == 60


async def test_job_missing_once_stays_open_twice_closes(
    db: AsyncSession, http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    company = await watched(db)
    alert_only = await upsert_job_from_source(
        db,
        posting(
            company_name="Acme Robotics",
            title="Marketing Analyst",
            source=JobSource.LINKEDIN,
            external_id="li-9",
            ats_provider=AtsProvider.GREENHOUSE,
        ),
    )
    route = board(respx_mock)
    route.respond(200, json={"jobs": [gh_job(1, "Business Analyst"), gh_job(2, "Data Analyst")]})
    llm = FakeLLM({"TitleTriage": [pick("Analyst")]})
    await poll_board(db, http, llm, settings, PREFS, company, now=NOW)
    route.respond(200, json={"jobs": [gh_job(1, "Business Analyst")]})

    once = await poll_board(db, http, llm, settings, PREFS, company, now=NOW + timedelta(hours=6))

    jobs = {j.ats_job_id: j for j in await jobs_of(db, company)}
    assert once.closed == 0
    assert jobs["2"].board_missed_polls == 1
    assert jobs["2"].closed_at is None

    later = NOW + timedelta(hours=12)
    twice = await poll_board(db, http, llm, settings, PREFS, company, now=later)

    jobs = {j.ats_job_id: j for j in await jobs_of(db, company)}
    assert twice.closed == 1
    assert jobs["2"].closed_at == later
    assert jobs["1"].closed_at is None
    assert jobs["1"].board_seen_at == later
    await db.refresh(alert_only)
    assert alert_only.closed_at is None


async def test_missing_job_with_an_application_under_way_stays_open(
    db: AsyncSession, http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    company = await watched(db)
    route = board(respx_mock)
    route.respond(200, json={"jobs": [gh_job(1, "Business Analyst")]})
    llm = FakeLLM({"TitleTriage": [pick("Analyst")]})
    await poll_board(db, http, llm, settings, PREFS, company, now=NOW)
    (job,) = await jobs_of(db, company)
    await make_application(db, job, ApplicationStatus.PENDING_REVIEW)
    route.respond(200, json={"jobs": [gh_job(2, "Forklift Operator")]})
    llm.add(TitleTriage, TitleTriage(relevant=[]))

    for hours in (6, 12, 18):
        result = await poll_board(
            db, http, llm, settings, PREFS, company, now=NOW + timedelta(hours=hours)
        )
        assert result.closed == 0

    (job,) = await jobs_of(db, company)
    assert job.closed_at is None
    # Not counted, so a high miss count always means the poller closed the job.
    assert job.board_missed_polls == 0


async def test_alert_job_and_polled_job_merge(
    db: AsyncSession, http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    company = await watched(db)
    alert = await upsert_job_from_source(
        db,
        posting(
            company_name="Acme Robotics",
            title="Business Analyst",
            location="Remote",
            source=JobSource.LINKEDIN,
            external_id="li-1",
            apply_url="https://www.linkedin.com/jobs/view/1",
            url="https://www.linkedin.com/jobs/view/1",
        ),
    )
    board(respx_mock).respond(200, json={"jobs": [gh_job(1, "Business Analyst")]})
    llm = FakeLLM({"TitleTriage": [pick("Analyst")]})

    result = await poll_board(db, http, llm, settings, PREFS, company, now=NOW)

    assert result.new == 1
    (job,) = await jobs_of(db, company)
    assert job.id == alert.id
    assert job.ats_job_id == "1"
    sources = set(
        await db.scalars(select(JobSourceRecord.source).where(JobSourceRecord.job_id == job.id))
    )
    assert sources == {JobSource.LINKEDIN, JobSource.GREENHOUSE}


async def test_board_404_records_error_and_continues(
    db: AsyncSession, http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    gone = await watched(db, "Gone Widgets", "gonewidgets", polled_at=NOW - timedelta(days=2))
    fine = await watched(db, polled_at=NOW - timedelta(days=1), failures=2)
    board(respx_mock, "gonewidgets").respond(404, json={"status": 404, "error": "Not found"})
    board(respx_mock).respond(200, json={"jobs": [gh_job(1, "Business Analyst")]})
    llm = FakeLLM({"TitleTriage": [pick("Analyst")]})

    results = await poll_due_boards(db, http, llm, settings, PREFS, now=NOW, deadline=FAR_OFF)

    assert [r.company_id for r in results] == [gone.id, fine.id]
    assert results[0].error is not None
    assert "404" in results[0].error
    assert results[1].error is None
    assert results[1].new == 1
    gone, fine = await reload(db, gone), await reload(db, fine)
    assert (gone.board_poll_failures, gone.board_polled_at, gone.watched) == (1, NOW, True)
    assert gone.board_poll_error
    assert "404" in gone.board_poll_error
    assert (fine.board_poll_failures, fine.board_poll_error) == (0, None)


async def test_five_failures_unwatch(
    db: AsyncSession, http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    company = await watched(db, failures=4)
    board(respx_mock).mock(side_effect=httpx.ConnectTimeout("timed out"))

    result = await poll_board(db, http, FakeLLM(), settings, PREFS, company, now=NOW)

    assert result.error
    assert company.board_poll_failures == 5
    assert company.watched is False
    assert company.board_poll_error == result.error


async def test_due_boards_oldest_first_and_capped(
    db: AsyncSession, http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    never = await watched(db, "Never Polled", "neverpolled")
    old = await watched(db, "Old Board", "oldboard", polled_at=NOW - timedelta(hours=20))
    await watched(db, "Older Board", "olderboard", polled_at=NOW - timedelta(hours=10))
    await watched(db, "Fresh Board", "freshboard", polled_at=NOW - timedelta(hours=1))
    unwatched = await watched(db, "Quiet Board", "quietboard")
    unwatched.watched = False
    await db.flush()
    respx_mock.get(url__regex=rf"{API}/\w+/jobs").respond(200, json={"jobs": []})
    capped = settings.model_copy(update={"board_polls_per_run": 2})

    results = await poll_due_boards(db, http, FakeLLM(), capped, PREFS, now=NOW, deadline=FAR_OFF)

    assert [r.company_id for r in results] == [never.id, old.id]


async def test_workday_boards_are_left_for_later(
    db: AsyncSession, http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    workday = await watched(
        db, "Big Industrial", "bigindustrial.wd5/External", provider=AtsProvider.WORKDAY
    )

    results = await poll_due_boards(db, http, FakeLLM(), settings, PREFS, now=NOW, deadline=FAR_OFF)

    assert results == []
    workday = await reload(db, workday)
    assert (workday.board_polled_at, workday.board_poll_failures) == (None, 0)
    assert not respx_mock.calls


async def test_deadline_stops_starting_boards(
    db: AsyncSession,
    http: httpx.AsyncClient,
    respx_mock: respx.MockRouter,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first = await watched(db, "First Board", "firstboard", polled_at=NOW - timedelta(days=2))
    second = await watched(db, "Second Board", "secondboard", polled_at=NOW - timedelta(days=1))
    respx_mock.get(url__regex=rf"{API}/\w+/jobs").respond(200, json={"jobs": []})
    clock = iter([0.0, 100.0])
    monkeypatch.setattr(board_polling, "monotonic", lambda: next(clock))

    results = await poll_due_boards(db, http, FakeLLM(), settings, PREFS, now=NOW, deadline=50.0)

    assert [r.company_id for r in results] == [first.id]
    second = await reload(db, second)
    assert second.board_polled_at == NOW - timedelta(days=1)


async def test_a_failing_board_does_not_undo_the_others(
    db: AsyncSession, http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    fine = await watched(db, polled_at=NOW - timedelta(days=2))
    broken = await watched(db, "Broken Gears", "brokengears", polled_at=NOW - timedelta(days=1))
    board(respx_mock).respond(200, json={"jobs": [gh_job(1, "Business Analyst")]})
    board(respx_mock, "brokengears").respond(200, json={"jobs": [gh_job(7, "Business Analyst")]})
    llm = FakeLLM({"TitleTriage": [pick("Analyst"), LLMUnavailable("overloaded")]})

    results = await poll_due_boards(db, http, llm, settings, PREFS, now=NOW, deadline=FAR_OFF)

    assert results[0].new == 1
    assert results[1].error
    assert "overloaded" in results[1].error
    assert len(await jobs_of(db, await reload(db, fine))) == 1
    broken = await reload(db, broken)
    # Not the board's fault, so it isn't counted against it and is tried again next run.
    assert (broken.board_polled_at, broken.board_poll_failures) == (NOW - timedelta(days=1), 0)


SR_API = "https://api.smartrecruiters.com/v1/companies"


def sr_board(respx_mock: respx.MockRouter, ids: list[int]) -> None:
    def page(request: httpx.Request) -> httpx.Response:
        offset = int(request.url.params["offset"])
        limit = int(request.url.params["limit"])
        content = [
            {"id": str(n), "name": f"Business Analyst {n}", "location": {"city": "Remote"}}
            for n in ids[offset : offset + limit]
        ]
        return httpx.Response(200, json={"content": content, "totalFound": len(ids)})

    respx_mock.get(f"{SR_API}/acmerobotics/postings").mock(side_effect=page)
    respx_mock.get(url__regex=rf"{SR_API}/acmerobotics/postings/\d+").respond(200, json={})


async def test_truncated_listing_closes_nothing(
    db: AsyncSession,
    http: httpx.AsyncClient,
    respx_mock: respx.MockRouter,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    company = await watched(db, provider=AtsProvider.SMARTRECRUITERS)
    sr_board(respx_mock, [1, 2, 3, 4, 5])
    llm = FakeLLM({"TitleTriage": [pick("Analyst"), pick("Analyst")]})
    await poll_board(db, http, llm, settings, PREFS, company, now=NOW)
    assert len(await jobs_of(db, company)) == 5

    # The board grew past what one poll reads: only the first four come back.
    monkeypatch.setattr("teky.ats.smartrecruiters.PAGE_SIZE", 2)
    monkeypatch.setattr("teky.ats.smartrecruiters.MAX_PAGES", 2)
    sr_board(respx_mock, [6, 1, 2, 3, 4, 5])
    for hours in (6, 12):
        result = await poll_board(
            db, http, llm, settings, PREFS, company, now=NOW + timedelta(hours=hours)
        )
        assert (result.closed, result.error) == (0, None)

    jobs = {j.ats_job_id: j for j in await jobs_of(db, company)}
    assert set(jobs) == {"1", "2", "3", "4", "5", "6"}
    assert all(j.closed_at is None for j in jobs.values())
    assert jobs["5"].board_missed_polls == 0
    assert jobs["1"].board_seen_at == NOW + timedelta(hours=12)


async def seen_job(db: AsyncSession, company: Company, job_id: str, *, missed: int = 0) -> Job:
    assert company.ats_provider is not None
    job = await upsert_job_from_source(
        db,
        posting(
            company_name=company.name,
            title="Business Analyst",
            source=JobSource(company.ats_provider.value),
            external_id=job_id,
            ats_provider=company.ats_provider,
            ats_job_id=job_id,
        ),
    )
    job.board_seen_at = NOW - timedelta(days=1)
    job.board_missed_polls = missed
    await db.flush()
    return job


async def test_lever_404_counts_as_failure(
    db: AsyncSession, http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    company = await watched(db, provider=AtsProvider.LEVER, failures=4)
    job = await seen_job(db, company, "lever-1", missed=1)
    for host in ("https://api.lever.co", "https://api.eu.lever.co"):
        respx_mock.get(f"{host}/v0/postings/acmerobotics").respond(404, json={"ok": False})

    result = await poll_board(db, http, FakeLLM(), settings, PREFS, company, now=NOW)

    assert result.error
    assert company.board_poll_error == result.error
    assert (company.board_poll_failures, company.watched) == (5, False)
    await db.refresh(job)
    assert (job.closed_at, job.board_missed_polls) == (None, 1)


async def test_empty_listing_with_open_jobs_is_a_failure(
    db: AsyncSession, http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    company = await watched(db)
    job = await seen_job(db, company, "1", missed=1)
    board(respx_mock).respond(200, json={"jobs": []})

    result = await poll_board(db, http, FakeLLM(), settings, PREFS, company, now=NOW)

    assert result.error == "board returned no jobs"
    assert (company.board_poll_failures, company.board_poll_error) == (1, result.error)
    await db.refresh(job)
    assert (job.closed_at, job.board_missed_polls) == (None, 1)


async def test_job_closed_by_poll_reopens_when_listed_again(
    db: AsyncSession, http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    company = await watched(db)
    job = await seen_job(db, company, "1", missed=2)
    job.closed_at = NOW - timedelta(hours=6)
    await db.flush()
    board(respx_mock).respond(200, json={"jobs": [gh_job(1, "Business Analyst")]})

    await poll_board(db, http, FakeLLM(), settings, PREFS, company, now=NOW)

    await db.refresh(job)
    assert (job.closed_at, job.board_missed_polls, job.board_seen_at) == (None, 0, NOW)


async def test_job_closed_otherwise_stays_closed(
    db: AsyncSession, http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    company = await watched(db)
    job = await seen_job(db, company, "1")
    job.closed_at = NOW - timedelta(hours=6)
    await db.flush()
    board(respx_mock).respond(200, json={"jobs": [gh_job(1, "Business Analyst")]})

    await poll_board(db, http, FakeLLM(), settings, PREFS, company, now=NOW)

    await db.refresh(job)
    assert job.closed_at == NOW - timedelta(hours=6)
    assert job.board_seen_at == NOW


async def test_triage_error_records_error_and_moves_on(
    db: AsyncSession, http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    company = await watched(db, polled_at=NOW - timedelta(days=1), failures=1)
    await db.commit()
    board(respx_mock).respond(200, json={"jobs": [gh_job(1, "Business Analyst")]})
    llm = FakeLLM({"TitleTriage": [ValueError("relevant is not a list")]})

    (result,) = await poll_due_boards(db, http, llm, settings, PREFS, now=NOW, deadline=FAR_OFF)

    assert result.error
    company = await reload(db, company)
    assert company.board_polled_at == NOW
    assert company.board_poll_error
    assert "relevant is not a list" in company.board_poll_error
    assert company.board_poll_failures == 1
    assert await jobs_of(db, company) == []
