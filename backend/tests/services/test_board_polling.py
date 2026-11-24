import json
import re
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from itertools import chain, repeat
from typing import Any

import httpx
import pytest
import respx
import structlog.testing
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from teky.config import Settings
from teky.db.models import Company, Job, JobSourceRecord
from teky.domain.applications import ApplicationStatus
from teky.domain.enums import AtsProvider, DescriptionSource, JobSource
from teky.http import create_http_client
from teky.llm.base import LLMUnavailable
from teky.llm.fake import FakeLLM, LLMCall
from teky.preferences import ExcludedKeywords, Preferences
from teky.services import board_polling
from teky.services.board_polling import PollResult, poll_board, poll_due_boards
from teky.services.jobs import upsert_company, upsert_job_from_source
from teky.services.title_triage import TitleTriage
from tests.factories import make_application, posting

pytestmark = pytest.mark.db

NOW = datetime(2026, 11, 8, 12, tzinfo=UTC)
API = "https://boards-api.greenhouse.io/v1/boards"
PREFS = Preferences(
    titles=["Business Analyst"], excluded_keywords=ExcludedKeywords(title=["Director"])
)
FAR_OFF = float("inf")
WD_SLUG = "acme|wd5|External"
WD_API = "https://acme.wd5.myworkdayjobs.com/wday/cxs/acme/External"
ICIMS_SLUG = "careers-acme"
ICIMS_HOST = "https://careers-acme.icims.com"
SF_SLUG = "jobs.acme.example"
SF_HOST = "https://jobs.acme.example"
TALEO_SLUG = "acme|ex"
ORACLE_SLUG = "abcd.fa.us2.oraclecloud.com|CX_1"
TALEO_HOST = "https://acme.taleo.net"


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


def wd_job(req: str, title: str) -> dict[str, Any]:
    return {"title": title, "externalPath": f"/job/Remote/{req}", "postedOn": "Posted Today"}


def wd_search(
    respx_mock: respx.MockRouter, results: dict[str, list[dict[str, Any]]]
) -> respx.Route:
    """Answers each Workday search by its searchText; anything unlisted finds nothing."""

    def reply(request: httpx.Request) -> httpx.Response:
        found = results.get(json.loads(request.content)["searchText"], [])
        return httpx.Response(200, json={"total": len(found), "jobPostings": found})

    respx_mock.get(url__regex=rf"{WD_API}/job/.*").respond(
        200, json={"jobPostingInfo": {"jobDescription": "<p>Work on the numbers.</p>"}}
    )
    return respx_mock.post(f"{WD_API}/jobs").mock(side_effect=reply)


def searched(route: respx.Route) -> list[str]:
    return [json.loads(call.request.content)["searchText"] for call in route.calls]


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


async def test_a_practice_run_doesnt_keep_a_missing_job_open(
    db: AsyncSession, http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    company = await watched(db)
    route = board(respx_mock)
    route.respond(200, json={"jobs": [gh_job(1, "Business Analyst")]})
    llm = FakeLLM({"TitleTriage": [pick("Analyst")]})
    await poll_board(db, http, llm, settings, PREFS, company, now=NOW)
    (job,) = await jobs_of(db, company)
    await make_application(db, job, ApplicationStatus.PENDING_REVIEW, practice=True)
    route.respond(200, json={"jobs": [gh_job(2, "Forklift Operator")]})
    llm.add(TitleTriage, TitleTriage(relevant=[]))

    for hours in (6, 12, 18):
        await poll_board(db, http, llm, settings, PREFS, company, now=NOW + timedelta(hours=hours))

    (job,) = await jobs_of(db, company)
    assert job.closed_at is not None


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


async def test_a_listed_job_with_a_gmail_apply_link_gets_the_boards(
    db: AsyncSession, http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    company = await watched(db)
    job = await seen_job(db, company, "1")
    job.apply_url = "https://mail.google.com/mail/u/0/#all/a1"
    await db.flush()
    board(respx_mock).respond(200, json={"jobs": [gh_job(1, "Business Analyst")]})

    result = await poll_board(db, http, FakeLLM(), settings, PREFS, company, now=NOW)

    assert result.new == 0
    await db.refresh(job)
    assert job.apply_url == "https://boards.greenhouse.io/acmerobotics/jobs/1"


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


async def test_workday_polls_each_title_and_merges(
    db: AsyncSession, http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    company = await watched(db, "Acme Robotics", WD_SLUG, provider=AtsProvider.WORKDAY)
    route = wd_search(
        respx_mock,
        {
            "Business Analyst": [wd_job("R1", "Business Analyst"), wd_job("R2", "Data Analyst")],
            "Data Analyst": [wd_job("R2", "Data Analyst"), wd_job("R3", "SQL Analyst")],
            "sql": [wd_job("R3", "SQL Analyst"), wd_job("R4", "Reporting Analyst")],
        },
    )
    prefs = PREFS.model_copy(update={"titles": ["Business Analyst", "Data Analyst"]})
    prefs = prefs.model_copy(update={"keywords": ["sql", "data analyst"]})
    llm = FakeLLM({"TitleTriage": [pick("Analyst")]})

    result = await poll_board(db, http, llm, settings, prefs, company, now=NOW)

    assert searched(route) == ["Business Analyst", "Data Analyst", "sql"]
    assert result == PollResult(company.id, fetched=4, triaged=4, new=4, closed=0, error=None)
    (call,) = llm.calls
    assert sorted(listed(call).values()) == [
        "Business Analyst",
        "Data Analyst",
        "Reporting Analyst",
        "SQL Analyst",
    ]
    jobs = await jobs_of(db, company)
    assert [j.ats_job_id for j in jobs] == ["acme:R1", "acme:R2", "acme:R3", "acme:R4"]
    assert all(j.ats_provider is AtsProvider.WORKDAY and j.board_seen_at == NOW for j in jobs)
    assert all(j.description and "numbers" in j.description for j in jobs)


async def test_workday_caps_searches_at_8(
    db: AsyncSession, http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    company = await watched(db, "Acme Robotics", WD_SLUG, provider=AtsProvider.WORKDAY)
    route = wd_search(respx_mock, {})
    prefs = PREFS.model_copy(update={"titles": [f"Analyst {n}" for n in range(6)]})
    prefs = prefs.model_copy(update={"keywords": [f"Skill {n}" for n in range(6)]})

    await poll_board(db, http, FakeLLM(), settings, prefs, company, now=NOW)

    assert len(route.calls) == board_polling.MAX_TITLE_SEARCHES == 8
    assert searched(route)[-1] == "Skill 1"


async def test_workday_missing_job_is_not_closed(
    db: AsyncSession, http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    company = await watched(db, "Acme Robotics", WD_SLUG, provider=AtsProvider.WORKDAY)
    wd_search(respx_mock, {"Business Analyst": [wd_job("R1", "Business Analyst")]})
    llm = FakeLLM({"TitleTriage": [pick("Analyst")]})
    await poll_board(db, http, llm, settings, PREFS, company, now=NOW)

    respx_mock.clear()
    wd_search(respx_mock, {})
    for hours in (6, 12):
        result = await poll_board(
            db, http, llm, settings, PREFS, company, now=NOW + timedelta(hours=hours)
        )
        assert result.error is None

    (job,) = await jobs_of(db, company)
    assert (job.closed_at, job.board_missed_polls, job.board_seen_at) == (None, 0, NOW)
    assert (await reload(db, company)).board_poll_failures == 0


async def test_workday_search_failure_fails_the_poll(
    db: AsyncSession, http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    company = await watched(db, "Acme Robotics", WD_SLUG, provider=AtsProvider.WORKDAY)
    respx_mock.post(f"{WD_API}/jobs").respond(500)
    prefs = PREFS.model_copy(update={"keywords": ["SQL"]})

    result = await poll_board(db, http, FakeLLM(), settings, prefs, company, now=NOW)

    assert result.error is not None
    assert (await reload(db, company)).board_poll_failures == 1


async def test_rate_limited_workday_board_is_not_counted_against_it(
    db: AsyncSession, http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    limited = await watched(
        db,
        "Acme Robotics",
        WD_SLUG,
        provider=AtsProvider.WORKDAY,
        polled_at=NOW - timedelta(days=3),
    )
    skipped = await watched(
        db,
        "Globex",
        "globex|wd1|Careers",
        provider=AtsProvider.WORKDAY,
        polled_at=NOW - timedelta(days=2),
    )
    other = await watched(db, "Initech", "initech", polled_at=NOW - timedelta(days=1))
    search = respx_mock.post(f"{WD_API}/jobs").respond(429, headers={"Retry-After": "120"})
    respx_mock.get(f"{API}/initech/jobs").respond(200, json={"jobs": []})

    results = await poll_due_boards(db, http, FakeLLM(), settings, PREFS, now=NOW, deadline=FAR_OFF)

    assert [(r.company_id, r.error) for r in results] == [
        (limited.id, "rate limited"),
        (other.id, None),
    ]
    assert search.call_count == 1
    for name in (limited, skipped):
        fresh = await reload(db, name)
        assert (fresh.board_poll_failures, fresh.board_poll_error, fresh.watched) == (0, None, True)
    assert (await reload(db, limited)).board_polled_at == NOW - timedelta(days=3)
    assert (await reload(db, skipped)).board_polled_at == NOW - timedelta(days=2)
    assert (await reload(db, other)).board_polled_at == NOW


async def test_a_cooldown_from_an_earlier_poll_also_leaves_the_board_due(
    db: AsyncSession, http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    first = await watched(db, "Acme Robotics", WD_SLUG, provider=AtsProvider.WORKDAY)
    second = await watched(
        db, "Globex", "globex|wd1|Careers", provider=AtsProvider.WORKDAY, failures=4
    )
    search = respx_mock.post(f"{WD_API}/jobs").respond(429)

    await poll_board(db, http, FakeLLM(), settings, PREFS, first, now=NOW)
    result = await poll_board(db, http, FakeLLM(), settings, PREFS, second, now=NOW)

    assert result.error == "rate limited"
    assert search.call_count == 1
    second = await reload(db, second)
    assert (second.board_poll_failures, second.board_polled_at, second.watched) == (4, None, True)


async def test_a_429_from_another_provider_still_counts_as_a_failure(
    db: AsyncSession, http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    company = await watched(db)
    board(respx_mock).respond(429)

    result = await poll_board(db, http, FakeLLM(), settings, PREFS, company, now=NOW)

    assert result.error == "HTTP 429 from boards-api.greenhouse.io"
    assert company.board_poll_failures == 1


async def test_workday_due_boards_stop_at_deadline(
    db: AsyncSession,
    http: httpx.AsyncClient,
    respx_mock: respx.MockRouter,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first = await watched(
        db, "First Board", WD_SLUG, provider=AtsProvider.WORKDAY, polled_at=NOW - timedelta(days=2)
    )
    second = await watched(
        db,
        "Second Board",
        "globex|wd1|Careers",
        provider=AtsProvider.WORKDAY,
        polled_at=NOW - timedelta(days=1),
    )
    wd_search(respx_mock, {})
    clock = iter([0.0, 100.0])
    monkeypatch.setattr(board_polling, "monotonic", lambda: next(clock))

    results = await poll_due_boards(db, http, FakeLLM(), settings, PREFS, now=NOW, deadline=50.0)

    assert [r.company_id for r in results] == [first.id]
    assert (await reload(db, second)).board_polled_at == NOW - timedelta(days=1)


async def test_workday_stops_searching_past_the_deadline(
    db: AsyncSession,
    http: httpx.AsyncClient,
    respx_mock: respx.MockRouter,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    company = await watched(db, "Acme Robotics", WD_SLUG, provider=AtsProvider.WORKDAY)
    route = wd_search(respx_mock, {"Business Analyst": [wd_job("R1", "Business Analyst")]})
    prefs = PREFS.model_copy(update={"keywords": ["SQL", "Reporting"]})
    clock = iter([100.0])
    monkeypatch.setattr(board_polling, "monotonic", lambda: next(clock))
    llm = FakeLLM({"TitleTriage": [pick("Analyst")]})

    result = await poll_board(db, http, llm, settings, prefs, company, now=NOW, deadline=50.0)

    assert searched(route) == ["Business Analyst"]
    assert result.error is None
    (job,) = await jobs_of(db, company)
    assert job.ats_job_id == "acme:R1"
    assert (await reload(db, company)).board_polled_at == NOW


async def test_workday_never_sends_an_empty_search(
    db: AsyncSession, http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    company = await watched(db, "Acme Robotics", WD_SLUG, provider=AtsProvider.WORKDAY)
    route = wd_search(respx_mock, {"Business Analyst": [wd_job("R1", "Business Analyst")]})
    prefs = PREFS.model_copy(update={"titles": ["(Remote)", "Business Analyst"]})
    llm = FakeLLM({"TitleTriage": [pick("Analyst")]})

    await poll_board(db, http, llm, settings, prefs, company, now=NOW)

    assert searched(route) == ["Business Analyst"]


async def test_workday_with_no_usable_search_sends_nothing(
    db: AsyncSession, http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    company = await watched(db, "Acme Robotics", WD_SLUG, provider=AtsProvider.WORKDAY)
    route = wd_search(respx_mock, {})
    prefs = PREFS.model_copy(update={"titles": ["(Remote)"], "keywords": ["[Hybrid]"]})

    result = await poll_board(db, http, FakeLLM(), settings, prefs, company, now=NOW)

    assert not route.calls
    assert result.error is None


def icims_row(job_id: int, title: str) -> str:
    return f"""
<li class="iCIMS_JobCardItem"><div class="row">
<div class="col-xs-6 header left"><span class="sr-only field-label">Location</span>
<span>US-MO-Kansas City</span></div>
<div class="col-xs-12 title">
<a href="{ICIMS_HOST}/jobs/{job_id}/{title.lower().replace(" ", "-")}/job?in_iframe=1"
 class="iCIMS_Anchor" title="{job_id} - {title}"><h3>{title}</h3></a></div>
</div></li>"""


def icims_search(
    respx_mock: respx.MockRouter, results: dict[str, list[tuple[int, str]]], *, more: bool = False
) -> respx.Route:
    """Answers each iCIMS search by its keyword, as one page of results."""

    def reply(request: httpx.Request) -> httpx.Response:
        rows = "".join(
            icims_row(*row) for row in results.get(request.url.params["searchKeyword"], [])
        )
        return httpx.Response(
            200,
            html=('<link rel="next" href="/jobs/search?pr=1">' if more else "")
            + '<h2 class="iCIMS_SubHeader iCIMS_SubHeader_Jobs">Search Results</h2>'
            f'<ul class="iCIMS_JobsTable">{rows}</ul>',
        )

    respx_mock.get(f"{ICIMS_HOST}/robots.txt").respond(404)
    respx_mock.get(url__regex=rf"{ICIMS_HOST}/jobs/\d+/.*").respond(
        200,
        html='<script type="application/ld+json">'
        + json.dumps({"@type": "JobPosting", "description": "<p>Work on the numbers.</p>"})
        + "</script>",
    )
    return respx_mock.get(f"{ICIMS_HOST}/jobs/search").mock(side_effect=reply)


async def test_icims_polls_each_title_and_merges(
    db: AsyncSession, http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    company = await watched(db, "Acme Robotics", ICIMS_SLUG, provider=AtsProvider.ICIMS)
    route = icims_search(
        respx_mock,
        {
            "Business Analyst": [(1, "Business Analyst"), (2, "Data Analyst")],
            "sql": [(2, "Data Analyst"), (3, "SQL Analyst")],
        },
    )
    prefs = PREFS.model_copy(update={"keywords": ["sql"]})
    llm = FakeLLM({"TitleTriage": [pick("Analyst")]})

    result = await poll_board(db, http, llm, settings, prefs, company, now=NOW)

    assert [c.request.url.params["searchKeyword"] for c in route.calls] == [
        "Business Analyst",
        "sql",
    ]
    assert result == PollResult(company.id, fetched=3, triaged=3, new=3, closed=0, error=None)
    jobs = await jobs_of(db, company)
    assert [j.ats_job_id for j in jobs] == [f"{ICIMS_SLUG}:{n}" for n in (1, 2, 3)]
    assert all(j.ats_provider is AtsProvider.ICIMS and j.board_seen_at == NOW for j in jobs)
    assert all(j.description and "numbers" in j.description for j in jobs)
    # One poll reads the board's robots.txt once, for its searches and job pages alike.
    assert [c.request.url.path for c in respx_mock.calls].count("/robots.txt") == 1
    sources = await db.scalars(
        select(JobSourceRecord.source).where(JobSourceRecord.job_id.in_([j.id for j in jobs]))
    )
    assert set(sources) == {JobSource.ICIMS}

    respx_mock.clear()
    icims_search(respx_mock, {})
    for hours in (6, 12):
        later = await poll_board(
            db, http, llm, settings, prefs, company, now=NOW + timedelta(hours=hours)
        )
        assert later.error is None
    assert all(j.closed_at is None for j in await jobs_of(db, company))


async def test_icims_logs_a_capped_search(
    db: AsyncSession,
    http: httpx.AsyncClient,
    respx_mock: respx.MockRouter,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cap = structlog.testing.CapturingLogger()
    monkeypatch.setattr(board_polling, "log", cap)
    company = await watched(db, "Acme Robotics", ICIMS_SLUG, provider=AtsProvider.ICIMS)
    icims_search(respx_mock, {"Business Analyst": [(1, "Business Analyst")]}, more=True)

    await poll_board(
        db, http, FakeLLM({"TitleTriage": [pick("zzz")]}), settings, PREFS, company, now=NOW
    )

    logged = {call.args[0]: call.kwargs for call in cap.calls}
    assert logged["board_poll.icims_capped"] == {
        "company": "Acme Robotics",
        "search": "Business Analyst",
    }


def sf_row(job_id: int, title: str) -> str:
    slug = f"Kansas-City-{title.replace(' ', '-')}-MO-64108"
    return f"""
<tr class="data-row"><td class="colTitle">
<span class="jobTitle hidden-phone">
<a href="/job/{slug}/{job_id}/" class="jobTitle-link">{title}</a></span>
</td><td class="colLocation"><span class="jobLocation">Kansas City, MO, US, 64108</span></td>
<td class="colDate"><span class="jobDate">Nov 2, 2026</span></td></tr>"""


def sf_search(
    respx_mock: respx.MockRouter, results: dict[str, list[tuple[int, str]]], *, total: int = 0
) -> respx.Route:
    """Answers each SuccessFactors search by its keyword, as one page of results."""

    def reply(request: httpx.Request) -> httpx.Response:
        found = results.get(request.url.params["q"], [])
        rows = "".join(sf_row(*row) for row in found)
        return httpx.Response(
            200,
            html='<script src="/platform/js/j2w/min/j2w.core.min.js"></script>'
            '<link href="//rmkcdn.successfactors.com/a1b2/css/site.css" rel="stylesheet">'
            f"<span>Results <b>1 - {len(found)}</b> of <b>{total or len(found)}</b></span>"
            f'<table id="searchresults"><tbody>{rows}</tbody></table>',
        )

    respx_mock.get(f"{SF_HOST}/robots.txt").respond(404)
    respx_mock.get(url__regex=rf"{SF_HOST}/job/.*").respond(
        200,
        html='<div itemscope itemtype="http://schema.org/JobPosting">'
        '<span itemprop="description"><p>Work on the numbers.</p></span></div>',
    )
    return respx_mock.get(f"{SF_HOST}/search/").mock(side_effect=reply)


async def test_successfactors_polls_each_title_and_merges(
    db: AsyncSession, http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    company = await watched(db, "Acme Robotics", SF_SLUG, provider=AtsProvider.SUCCESSFACTORS)
    route = sf_search(
        respx_mock,
        {
            "Business Analyst": [(1, "Business Analyst"), (2, "Data Analyst")],
            "sql": [(2, "Data Analyst"), (3, "SQL Analyst")],
        },
    )
    prefs = PREFS.model_copy(update={"keywords": ["sql"]})
    llm = FakeLLM({"TitleTriage": [pick("Analyst")]})

    result = await poll_board(db, http, llm, settings, prefs, company, now=NOW)

    assert [c.request.url.params["q"] for c in route.calls] == ["Business Analyst", "sql"]
    assert result == PollResult(company.id, fetched=3, triaged=3, new=3, closed=0, error=None)
    jobs = await jobs_of(db, company)
    assert [j.ats_job_id for j in jobs] == [f"{SF_SLUG}:{n}" for n in (1, 2, 3)]
    assert all(j.ats_provider is AtsProvider.SUCCESSFACTORS for j in jobs)
    assert all(j.description and "numbers" in j.description for j in jobs)
    assert jobs[0].location == "Kansas City, MO"
    assert [c.request.url.path for c in respx_mock.calls].count("/robots.txt") == 1
    sources = await db.scalars(
        select(JobSourceRecord.source).where(JobSourceRecord.job_id.in_([j.id for j in jobs]))
    )
    assert set(sources) == {JobSource.SUCCESSFACTORS}

    respx_mock.clear()
    sf_search(respx_mock, {})
    for hours in (6, 12):
        later = await poll_board(
            db, http, llm, settings, prefs, company, now=NOW + timedelta(hours=hours)
        )
        assert later.error is None
    assert all(j.closed_at is None for j in await jobs_of(db, company))


async def test_successfactors_logs_a_capped_search(
    db: AsyncSession,
    http: httpx.AsyncClient,
    respx_mock: respx.MockRouter,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cap = structlog.testing.CapturingLogger()
    monkeypatch.setattr(board_polling, "log", cap)
    company = await watched(db, "Acme Robotics", SF_SLUG, provider=AtsProvider.SUCCESSFACTORS)
    sf_search(respx_mock, {"Business Analyst": [(1, "Business Analyst")]}, total=900)

    await poll_board(
        db, http, FakeLLM({"TitleTriage": [pick("zzz")]}), settings, PREFS, company, now=NOW
    )

    logged = {call.args[0]: call.kwargs for call in cap.calls}
    assert logged["board_poll.successfactors_capped"] == {
        "company": "Acme Robotics",
        "search": "Business Analyst",
    }


def taleo_search(
    respx_mock: respx.MockRouter, results: dict[str, list[tuple[int, str]]], *, total: int = 0
) -> respx.Route:
    """Answers each Taleo search by its keyword, as one page of results."""

    def reply(request: httpx.Request) -> httpx.Response:
        found = results.get(json.loads(request.content)["fieldData"]["fields"]["KEYWORD"], [])
        rows = [
            {
                "jobId": str(job_id),
                "contestNo": f"R{job_id}",
                "column": [title, '["US-Missouri-Kansas City"]', "Nov 2, 2026"],
                "linkedColumn": 0,
                "locationsColumns": [1],
            }
            for job_id, title in found
        ]
        paging = {"currentPageNo": 1, "pageSize": 25, "totalCount": total or len(found)}
        return httpx.Response(200, json={"requisitionList": rows, "pagingData": paging})

    respx_mock.get(f"{TALEO_HOST}/robots.txt").respond(404)
    respx_mock.get(f"{TALEO_HOST}/careersection/ex/jobsearch.ftl").respond(
        200, html="<script>var require = {portalNo: '101', urlCode: 'ex'};</script>"
    )
    respx_mock.get(f"{TALEO_HOST}/careersection/ex/jobdetail.ftl").respond(
        200,
        html="<script>var x = {descRequisition: {_hlid: ['reqlistitem.description']}};"
        "api.fillList('requisitionDescriptionInterface', 'descRequisition', "
        "['!*!%3Cp%3EWork on the numbers.%3C/p%3E']);</script>",
    )
    return respx_mock.post(f"{TALEO_HOST}/careersection/rest/jobboard/searchjobs").mock(
        side_effect=reply
    )


async def test_taleo_polls_each_title_and_merges(
    db: AsyncSession, http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    company = await watched(db, "Acme Robotics", TALEO_SLUG, provider=AtsProvider.TALEO)
    route = taleo_search(
        respx_mock,
        {
            "Business Analyst": [(1, "Business Analyst"), (2, "Data Analyst")],
            "sql": [(2, "Data Analyst"), (3, "SQL Analyst")],
        },
    )
    prefs = PREFS.model_copy(update={"keywords": ["sql"]})
    llm = FakeLLM({"TitleTriage": [pick("Analyst")]})

    result = await poll_board(db, http, llm, settings, prefs, company, now=NOW)

    assert [
        json.loads(c.request.content)["fieldData"]["fields"]["KEYWORD"] for c in route.calls
    ] == [
        "Business Analyst",
        "sql",
    ]
    assert all(c.request.url.params["portal"] == "101" for c in route.calls)
    assert result == PollResult(company.id, fetched=3, triaged=3, new=3, closed=0, error=None)
    jobs = await jobs_of(db, company)
    assert [j.ats_job_id for j in jobs] == [f"{TALEO_SLUG}:{n}" for n in (1, 2, 3)]
    assert all(j.ats_provider is AtsProvider.TALEO for j in jobs)
    assert all(j.description and "numbers" in j.description for j in jobs)
    assert jobs[0].location == "Kansas City, Missouri"
    # The section page, with its portal number, and robots.txt are read once per poll.
    paths = [c.request.url.path for c in respx_mock.calls]
    assert paths.count("/robots.txt") == 1
    assert paths.count("/careersection/ex/jobsearch.ftl") == 1
    sources = await db.scalars(
        select(JobSourceRecord.source).where(JobSourceRecord.job_id.in_([j.id for j in jobs]))
    )
    assert set(sources) == {JobSource.TALEO}

    respx_mock.clear()
    taleo_search(respx_mock, {})
    for hours in (6, 12):
        later = await poll_board(
            db, http, llm, settings, prefs, company, now=NOW + timedelta(hours=hours)
        )
        assert later.error is None
    assert all(j.closed_at is None for j in await jobs_of(db, company))


async def test_taleo_logs_a_capped_search(
    db: AsyncSession,
    http: httpx.AsyncClient,
    respx_mock: respx.MockRouter,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cap = structlog.testing.CapturingLogger()
    monkeypatch.setattr(board_polling, "log", cap)
    company = await watched(db, "Acme Robotics", TALEO_SLUG, provider=AtsProvider.TALEO)
    taleo_search(respx_mock, {"Business Analyst": [(1, "Business Analyst")]}, total=900)

    await poll_board(
        db, http, FakeLLM({"TitleTriage": [pick("zzz")]}), settings, PREFS, company, now=NOW
    )

    logged = {call.args[0]: call.kwargs for call in cap.calls}
    assert logged["board_poll.taleo_capped"] == {
        "company": "Acme Robotics",
        "search": "Business Analyst",
    }


async def test_taleo_section_that_stopped_listing_fails_the_poll(
    db: AsyncSession, http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    company = await watched(db, "Acme Robotics", TALEO_SLUG, provider=AtsProvider.TALEO)
    respx_mock.get(f"{TALEO_HOST}/robots.txt").respond(404)
    respx_mock.get(f"{TALEO_HOST}/careersection/ex/jobsearch.ftl").respond(
        302, headers={"location": "https://careers.acme.example/search-jobs/"}
    )
    elsewhere = respx_mock.get(url__startswith="https://careers.acme.example/")

    result = await poll_board(db, http, FakeLLM(), settings, PREFS, company, now=NOW)

    assert result.error is not None
    assert "taleo" in result.error
    assert (await reload(db, company)).board_poll_failures == 1
    assert not elsewhere.calls


MALFORMED_SLUGS = {
    AtsProvider.ICIMS: ("www", "icims slug must be a customer's host label, got 'www'"),
    AtsProvider.SUCCESSFACTORS: (
        "acme",
        "successfactors slug must be an employer's career host, got 'acme'",
    ),
    AtsProvider.TALEO: ("acme", "taleo slug must be <tenant>|<career section>, got 'acme'"),
    AtsProvider.ORACLE: ("acme", "oracle slug must be <host>|<site>, got 'acme'"),
    AtsProvider.WORKDAY: ("acme", "workday slug must be tenant|wdN|site, got 'acme'"),
}


@pytest.mark.parametrize("provider", list(MALFORMED_SLUGS))
async def test_malformed_slug_is_a_failed_fetch_not_a_crash(
    db: AsyncSession,
    http: httpx.AsyncClient,
    respx_mock: respx.MockRouter,
    settings: Settings,
    provider: AtsProvider,
) -> None:
    slug, error = MALFORMED_SLUGS[provider]
    company = await watched(db, "Acme Robotics", slug, provider=provider)
    catch_all = respx_mock.route()

    result = await poll_board(db, http, FakeLLM(), settings, PREFS, company, now=NOW)

    assert result == PollResult(company.id, fetched=0, triaged=0, new=0, closed=0, error=error)
    company = await reload(db, company)
    assert (company.board_poll_failures, company.board_poll_error) == (1, error)
    assert (company.board_polled_at, company.watched) == (NOW, True)
    assert not catch_all.calls


@pytest.mark.parametrize(
    "board",
    [
        (AtsProvider.ICIMS, ICIMS_SLUG, "board_poll.icims_no_queries"),
        (AtsProvider.SUCCESSFACTORS, SF_SLUG, "board_poll.successfactors_no_queries"),
        (AtsProvider.TALEO, TALEO_SLUG, "board_poll.taleo_no_queries"),
        (AtsProvider.ORACLE, ORACLE_SLUG, "board_poll.oracle_no_queries"),
    ],
)
async def test_searched_board_with_no_title_to_search_sends_nothing(
    db: AsyncSession,
    http: httpx.AsyncClient,
    respx_mock: respx.MockRouter,
    settings: Settings,
    board: tuple[AtsProvider, str, str],
) -> None:
    provider, slug, event = board
    company = await watched(db, "Acme Robotics", slug, provider=provider)
    cap = structlog.testing.CapturingLogger()
    catch_all = respx_mock.route()
    empty = PREFS.model_copy(update={"titles": ["(Remote)"]})

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(board_polling, "log", cap)
        result = await poll_board(db, http, FakeLLM(), settings, empty, company, now=NOW)

    logged = {call.args[0]: call.kwargs for call in cap.calls}
    assert logged[event] == {"company": "Acme Robotics"}
    assert result.error is None
    assert not catch_all.calls


async def test_providers_without_a_client_are_not_polled(
    db: AsyncSession, http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    other = await watched(db, "Acme Robotics", "acme", provider=AtsProvider.OTHER)
    catch_all = respx_mock.route()

    results = await poll_due_boards(db, http, FakeLLM(), settings, PREFS, now=NOW, deadline=FAR_OFF)

    assert results == []
    assert not catch_all.calls
    assert (await reload(db, other)).board_polled_at is None


async def test_workday_logs_keep_their_names(
    db: AsyncSession,
    http: httpx.AsyncClient,
    respx_mock: respx.MockRouter,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cap = structlog.testing.CapturingLogger()
    monkeypatch.setattr(board_polling, "log", cap)
    company = await watched(db, "Acme Robotics", WD_SLUG, provider=AtsProvider.WORKDAY)
    page = [wd_job(f"R{n}", f"Role {n}") for n in range(20)]
    respx_mock.post(f"{WD_API}/jobs").respond(200, json={"total": 400, "jobPostings": page})

    await poll_board(
        db, http, FakeLLM({"TitleTriage": [pick("zzz")]}), settings, PREFS, company, now=NOW
    )
    empty = PREFS.model_copy(update={"titles": ["(Remote)"]})
    await poll_board(db, http, FakeLLM(), settings, empty, company, now=NOW)

    logged = {call.args[0]: call.kwargs for call in cap.calls}
    assert logged["board_poll.workday_capped"] == {
        "company": "Acme Robotics",
        "search": "Business Analyst",
        "total": 400,
    }
    assert logged["board_poll.workday_no_queries"] == {"company": "Acme Robotics"}


async def test_job_pages_stop_past_the_deadline(
    db: AsyncSession,
    http: httpx.AsyncClient,
    respx_mock: respx.MockRouter,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    company = await watched(db, "Acme Robotics", WD_SLUG, provider=AtsProvider.WORKDAY)
    wd_search(
        respx_mock,
        {"Business Analyst": [wd_job(f"R{n}", f"Business Analyst {n}") for n in range(3)]},
    )
    clock = iter([100.0])
    monkeypatch.setattr(board_polling, "monotonic", lambda: next(clock))
    llm = FakeLLM({"TitleTriage": [pick("Analyst")]})

    result = await poll_board(db, http, llm, settings, PREFS, company, now=NOW, deadline=50.0)

    assert result.new == 1
    assert len(await jobs_of(db, company)) == 1
    details = [c for c in respx_mock.calls if "/job/Remote/" in c.request.url.path]
    assert len(details) == 1


async def test_a_workday_429_on_a_job_page_stops_the_insert(
    db: AsyncSession, http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    company = await watched(db, "Acme Robotics", WD_SLUG, provider=AtsProvider.WORKDAY)
    wd_search(
        respx_mock,
        {"Business Analyst": [wd_job(f"R{n}", f"Business Analyst {n}") for n in range(3)]},
    )
    page = {"jobPostingInfo": {"jobDescription": "<p>Work on the numbers.</p>"}}
    details = respx_mock.get(url__regex=rf"{WD_API}/job/.*").mock(
        side_effect=[httpx.Response(200, json=page), httpx.Response(429)]
    )
    llm = FakeLLM({"TitleTriage": [pick("Analyst"), pick("Analyst")]})

    result = await poll_board(db, http, llm, settings, PREFS, company, now=NOW)

    assert (result.new, result.error) == (1, None)
    jobs = await jobs_of(db, company)
    assert len(jobs) == 1
    assert "Work on the numbers." in (jobs[0].description or "")
    assert details.call_count == 2

    # The rest were never saved, so the next poll fetches them, with their pages.
    details.mock(side_effect=None)
    details.respond(200, json=page)
    fast = settings.model_copy(update={"http_requests_per_second": 1000.0, "http_burst": 100})
    async with create_http_client(fast) as fresh:
        again = await poll_board(db, fresh, llm, settings, PREFS, company, now=NOW)

    assert again.new == 2
    jobs = await jobs_of(db, company)
    assert len(jobs) == 3
    assert all("Work on the numbers." in (job.description or "") for job in jobs)


async def test_a_429_on_a_non_workday_job_page_still_keeps_the_job(
    db: AsyncSession, http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    company = await watched(db, provider=AtsProvider.SMARTRECRUITERS)
    sr_board(respx_mock, [1, 2])
    respx_mock.get(url__regex=rf"{SR_API}/acmerobotics/postings/\d+").respond(429)
    llm = FakeLLM({"TitleTriage": [pick("Analyst")]})

    result = await poll_board(db, http, llm, settings, PREFS, company, now=NOW)

    assert (result.new, result.error) == (2, None)
    assert len(await jobs_of(db, company)) == 2


DETAIL_PAGE = {"jobPostingInfo": {"jobDescription": "<p>" + "Work on the numbers. " * 15 + "</p>"}}


def wd_board(
    respx_mock: respx.MockRouter, count: int, reply: Callable[[httpx.Request], httpx.Response]
) -> respx.Route:
    """A Workday board listing `count` jobs; `reply` answers their detail pages."""
    found = [wd_job(f"R{n:02}", "Business Analyst") for n in range(count)]
    wd_search(respx_mock, {"Business Analyst": found})
    # The same pattern as wd_search's detail route, so this replaces its answer.
    return respx_mock.get(url__regex=rf"{WD_API}/job/.*").mock(side_effect=reply)


def page_ok(_: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json=DETAIL_PAGE)


async def seen_without_description(
    db: AsyncSession, company: Company, count: int, *, fit: float | None = 0.8
) -> list[Job]:
    jobs = [await seen_job(db, company, f"acme:R{n:02}") for n in range(count)]
    for job in jobs:
        job.fit_score = fit
    await db.flush()
    return jobs


async def test_a_listed_workday_job_with_no_description_gets_it_on_the_next_poll(
    db: AsyncSession, http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    company = await watched(db, "Acme Robotics", WD_SLUG, provider=AtsProvider.WORKDAY)
    failing = {"on": True}

    def reply(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500) if failing["on"] else page_ok(request)

    details = wd_board(respx_mock, 1, reply)
    llm = FakeLLM({"TitleTriage": [pick("Analyst")]})
    first = await poll_board(db, http, llm, settings, PREFS, company, now=NOW)
    (job,) = await jobs_of(db, company)
    assert (first.new, job.description, job.description_source) == (1, None, None)
    # The page that just failed is tried again next poll, not straight away.
    assert (details.call_count, first.redescribed) == (4, 0)
    job.fit_score = 0.8
    job.fit_provisional = False
    await db.flush()

    failing["on"] = False
    again = await poll_board(db, http, llm, settings, PREFS, company, now=NOW + timedelta(hours=6))

    (job,) = await jobs_of(db, company)
    assert (again.new, again.redescribed, again.error) == (0, 1, None)
    assert "Work on the numbers." in (job.description or "")
    assert job.description_source is DescriptionSource.ATS
    assert job.fit_provisional is True


async def test_redescribe_stops_at_ten_per_poll(
    db: AsyncSession, http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    company = await watched(db, "Acme Robotics", WD_SLUG, provider=AtsProvider.WORKDAY)
    await seen_without_description(db, company, 12)
    details = wd_board(respx_mock, 12, page_ok)

    result = await poll_board(db, http, FakeLLM(), settings, PREFS, company, now=NOW)

    assert details.call_count == 10
    assert result.redescribed == 10
    left = [job for job in await jobs_of(db, company) if not job.description]
    assert len(left) == 2


async def test_redescribe_stops_on_a_workday_429(
    db: AsyncSession, http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    company = await watched(db, "Acme Robotics", WD_SLUG, provider=AtsProvider.WORKDAY)
    await seen_without_description(db, company, 3)
    details = wd_board(respx_mock, 3, lambda _: httpx.Response(429))

    result = await poll_board(db, http, FakeLLM(), settings, PREFS, company, now=NOW)

    assert details.call_count == 1
    assert (result.error, result.redescribed) == (None, 0)
    assert (await reload(db, company)).board_polled_at == NOW


async def test_redescribe_stops_on_any_rate_limit(
    db: AsyncSession, http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    company = await watched(db, provider=AtsProvider.SMARTRECRUITERS)
    for n in (1, 2, 3):
        (await seen_job(db, company, str(n))).fit_score = 0.8
    sr_board(respx_mock, [1, 2, 3])
    details = respx_mock.get(url__regex=rf"{SR_API}/acmerobotics/postings/\d+").respond(429)

    result = await poll_board(db, http, FakeLLM(), settings, PREFS, company, now=NOW)

    # One job's tries (the transport retries a 429), then the rest wait for the next poll.
    assert details.call_count == 4
    assert (result.error, result.redescribed) == (None, 0)


async def test_redescribe_stops_past_the_deadline(
    db: AsyncSession,
    http: httpx.AsyncClient,
    respx_mock: respx.MockRouter,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    company = await watched(db, "Acme Robotics", WD_SLUG, provider=AtsProvider.WORKDAY)
    await seen_without_description(db, company, 3)
    details = wd_board(respx_mock, 3, page_ok)
    clock = chain([10.0], repeat(100.0))
    monkeypatch.setattr(board_polling, "monotonic", lambda: next(clock))

    result = await poll_board(db, http, FakeLLM(), settings, PREFS, company, now=NOW, deadline=50.0)

    assert details.call_count == 1
    assert result.redescribed == 1


async def test_redescribe_skips_jobs_with_an_application_or_an_ats_description(
    db: AsyncSession, http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    company = await watched(db, "Acme Robotics", WD_SLUG, provider=AtsProvider.WORKDAY)
    plain, applied, short, rejected = await seen_without_description(db, company, 4)
    await make_application(db, applied, ApplicationStatus.PENDING_REVIEW)
    short.description = "Short text from the listing."
    short.description_source = DescriptionSource.ATS
    # The prefilter turned it down, so its description would never be used.
    rejected.fit_score = 0.0
    await db.flush()
    details = wd_board(respx_mock, 4, page_ok)

    result = await poll_board(db, http, FakeLLM(), settings, PREFS, company, now=NOW)

    assert details.call_count == 1
    assert result.redescribed == 1
    assert (await reload(db, company)).board_poll_error is None
    await db.refresh(plain)
    await db.refresh(applied)
    assert plain.description
    assert not applied.description


async def test_redescribe_is_skipped_when_the_insert_hit_a_workday_429(
    db: AsyncSession, http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    company = await watched(db, "Acme Robotics", WD_SLUG, provider=AtsProvider.WORKDAY)
    await seen_without_description(db, company, 1)
    details = wd_board(respx_mock, 2, lambda _: httpx.Response(429))
    llm = FakeLLM({"TitleTriage": [pick("Analyst")]})

    result = await poll_board(db, http, llm, settings, PREFS, company, now=NOW)

    assert details.call_count == 1
    assert (result.new, result.redescribed, result.error) == (0, 0, None)
