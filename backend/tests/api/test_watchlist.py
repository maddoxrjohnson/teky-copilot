from datetime import UTC, datetime

import httpx
import pytest
import respx
from sqlalchemy.ext.asyncio import AsyncSession

from teky.ats.discovery import record_discovery
from teky.config import Settings
from teky.db.models import Company
from teky.domain.enums import AtsProvider
from teky.services.jobs import upsert_company
from tests.factories import make_job

pytestmark = pytest.mark.db

GREENHOUSE = "https://boards-api.greenhouse.io/v1/boards"
NOW = datetime(2026, 11, 8, 12, tzinfo=UTC)


@pytest.fixture
def api_settings(settings: Settings) -> Settings:
    # Discovery probes several hosts; the default per-host pacing would only slow the test.
    return settings.model_copy(update={"http_requests_per_second": 1000.0, "http_burst": 100})


def mock_greenhouse_board(respx_mock: respx.MockRouter, slug: str, name: str) -> None:
    respx_mock.get(url__regex=r"/robots\.txt$").respond(404)
    respx_mock.get(f"{GREENHOUSE}/{slug}").respond(200, json={"name": name})
    respx_mock.get(url__startswith="https://api.smartrecruiters.com/").respond(
        200, json={"totalFound": 0, "content": []}
    )
    respx_mock.route().respond(404)


async def test_add_by_name_discovers_board(
    client: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    mock_greenhouse_board(respx_mock, "acmerobotics", "Acme Robotics")

    resp = await client.post("/api/watchlist", json={"name": "Acme Robotics"})

    assert resp.status_code == 200
    row = resp.json()
    assert row["name"] == "Acme Robotics"
    assert (row["ats_provider"], row["ats_slug"]) == ("greenhouse", "acmerobotics")
    assert (row["watched"], row["watch_source"]) == (True, "user")
    assert row["open_jobs"] == 0
    listed = (await client.get("/api/watchlist")).json()
    assert [r["company_id"] for r in listed["items"]] == [row["company_id"]]


async def test_add_without_a_board_is_still_watched(
    client: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    mock_greenhouse_board(respx_mock, "somewhereelse", "Somewhere Else")

    resp = await client.post("/api/watchlist", json={"name": "Quiet Hollow Farms"})

    row = resp.json()
    assert (row["ats_provider"], row["ats_slug"]) == (None, None)
    assert (row["watched"], row["watch_source"]) == (True, "user")


async def test_add_by_careers_url_stores_it(
    client: httpx.AsyncClient, respx_mock: respx.MockRouter, db: AsyncSession
) -> None:
    respx_mock.get("https://acme.example/careers").respond(
        200,
        html='<a href="https://boards.greenhouse.io/acmerobotics">Open roles</a>',
    )
    mock_greenhouse_board(respx_mock, "acmerobotics", "Acme Robotics")

    resp = await client.post("/api/watchlist", json={"careers_url": "https://acme.example/careers"})

    row = resp.json()
    assert row["name"] == "Acme"
    assert row["ats_slug"] == "acmerobotics"
    company = await db.get(Company, row["company_id"])
    assert company is not None
    assert company.careers_url == "https://acme.example/careers"


@pytest.mark.parametrize("body", [{}, {"name": "  "}, {"name": None, "careers_url": ""}])
async def test_add_requires_name_or_url(client: httpx.AsyncClient, body: dict[str, str]) -> None:
    resp = await client.post("/api/watchlist", json=body)

    assert resp.status_code == 422


@pytest.mark.parametrize(
    "body", [{"name": "x" * 301}, {"careers_url": "https://acme.example/" + "x" * 2000}]
)
async def test_add_rejects_overlong_name(client: httpx.AsyncClient, body: dict[str, str]) -> None:
    resp = await client.post("/api/watchlist", json=body)

    assert resp.status_code == 422


async def test_unwatch_sticks_after_discovery(client: httpx.AsyncClient, db: AsyncSession) -> None:
    company = await upsert_company(db, "Acme Robotics", ats_provider=AtsProvider.GREENHOUSE)
    company.watched = True
    company.watch_source = "discovered"
    await db.flush()

    resp = await client.patch(f"/api/watchlist/{company.id}", json={"watched": False})

    assert resp.status_code == 200
    assert (resp.json()["watched"], resp.json()["watch_source"]) == (False, "user")
    record_discovery(company, (AtsProvider.GREENHOUSE, "acmerobotics"), NOW)
    assert company.watched is False


async def test_watching_again_clears_the_failure_count(
    client: httpx.AsyncClient, db: AsyncSession
) -> None:
    company = await upsert_company(db, "Acme Robotics")
    company.board_poll_failures = 5
    company.board_poll_error = "HTTP 404"
    await db.flush()

    resp = await client.patch(f"/api/watchlist/{company.id}", json={"watched": True})

    assert resp.json()["watched"] is True
    assert resp.json()["board_poll_error"] is None
    await db.refresh(company)
    assert company.board_poll_failures == 0


async def test_patch_unknown_company_is_404(client: httpx.AsyncClient) -> None:
    resp = await client.patch(
        "/api/watchlist/00000000-0000-0000-0000-000000000000", json={"watched": False}
    )

    assert resp.status_code == 404


async def test_list_shows_poll_error_and_open_jobs(
    client: httpx.AsyncClient, db: AsyncSession
) -> None:
    job = await make_job(db, "Analyst", company="Acme Robotics")
    await make_job(db, "Planner", company="Acme Robotics")
    await make_job(db, "Old role", company="Acme Robotics", closed=True)
    company = await db.get(Company, job.company_id)
    assert company is not None
    company.watched = True
    company.watch_source = "discovered"
    company.ats_provider = AtsProvider.LEVER
    company.ats_slug = "acme-robotics"
    company.board_polled_at = NOW
    company.board_poll_error = "HTTP 404"
    await make_job(db, "Other", company="Not Watched Inc")
    await db.flush()

    resp = await client.get("/api/watchlist")

    body = resp.json()
    by_name = {r["name"]: r for r in body["items"]}
    row = by_name["Acme Robotics"]
    assert row["open_jobs"] == 2
    assert row["board_poll_error"] == "HTTP 404"
    assert row["board_polled_at"].startswith("2026-11-08T12:00:00")
    assert (row["ats_provider"], row["ats_slug"]) == ("lever", "acme-robotics")
    assert body["total"] == len(body["items"])
    # Companies nobody watches or added stay off the list.
    assert "Not Watched Inc" not in by_name
