from datetime import UTC, datetime, timedelta

import httpx
import pytest
import respx
from sqlalchemy.ext.asyncio import AsyncSession

from teky.ats import discover_ats, discover_company_ats, slug_candidates
from teky.ats.discovery import detect_embedded_ats
from teky.config import Settings
from teky.domain.enums import AtsProvider
from teky.services.jobs import upsert_company
from tests.ats.conftest import fixture

GREENHOUSE = "https://boards-api.greenhouse.io/v1/boards"
LEVER = "https://api.lever.co/v0/postings"
ASHBY = "https://api.ashbyhq.com/posting-api/job-board"
NOW = datetime(2026, 10, 20, tzinfo=UTC)


def everything_else_misses(respx_mock: respx.MockRouter) -> respx.Route:
    # Unknown companies get an empty 200 from SmartRecruiters rather than a 404.
    respx_mock.get(url__startswith="https://api.smartrecruiters.com/").respond(
        200, json={"totalFound": 0, "content": []}
    )
    return respx_mock.route().respond(404)


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("Acme Robotics, Inc.", ["acmerobotics", "acme-robotics", "acme"]),
        ("Stripe", ["stripe"]),
        ("The Trade Desk", ["tradedesk", "trade-desk", "trade"]),
        ("Scale AI", ["scaleai", "scale-ai", "scale"]),
        ("General Motors", ["generalmotors", "general-motors"]),
        ("AT&T", ["att", "at-t"]),
        ("Crédit Karma, Inc.", ["creditkarma", "credit-karma", "credit"]),
        ("株式会社メルカリ", []),
    ],
)
def test_slug_candidates(name: str, expected: list[str]) -> None:
    assert slug_candidates(name) == expected


@pytest.mark.parametrize(
    ("html", "expected"),
    [
        (
            '<script src="https://boards.greenhouse.io/embed/job_board/js?for=acme"></script>',
            (AtsProvider.GREENHOUSE, "acme"),
        ),
        (
            '<a href="https://job-boards.greenhouse.io/acme/jobs/123">',
            (AtsProvider.GREENHOUSE, "acme"),
        ),
        ('<iframe src="https://jobs.lever.co/widgetco?embed=1">', (AtsProvider.LEVER, "widgetco")),
        ('{"url":"https:\\/\\/jobs.ashbyhq.com\\/lumen\\/embed"}', (AtsProvider.ASHBY, "lumen")),
        (
            '<a href="https://careers.smartrecruiters.com/Globex/">Jobs</a>',
            (AtsProvider.SMARTRECRUITERS, "Globex"),
        ),
        (
            '<a href="https://initech.wd5.myworkdayjobs.com/en-US/External/job/X_R1">',
            (AtsProvider.WORKDAY, "initech|wd5|External"),
        ),
        (
            "fetch('https://initech.wd1.myworkdayjobs.com/wday/cxs/initech/Careers/jobs')",
            (AtsProvider.WORKDAY, "initech|wd1|Careers"),
        ),
        ('<a href="https://boards.greenhouse.io/embed">', None),
        ("<p>We are hiring! Email jobs@acme.example</p>", None),
    ],
)
def test_detect_embedded_ats(html: str, expected: tuple[AtsProvider, str] | None) -> None:
    assert detect_embedded_ats(html) == expected


async def test_careers_page_embed_wins(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    respx_mock.get("https://acme.example/careers").respond(
        200,
        html='<div id="grnhse_app"></div><script src="https://boards.greenhouse.io/embed/job_board/js?for=acmeinc"></script>',
    )
    respx_mock.get(f"{GREENHOUSE}/acmeinc").respond(200, json={"name": "Acme"})
    found = await discover_ats(http, "Acme Robotics", "https://acme.example/careers")
    assert found == (AtsProvider.GREENHOUSE, "acmeinc")


async def test_careers_page_redirecting_to_an_ats_counts(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    respx_mock.get("https://acme.example/jobs").respond(
        301, headers={"Location": "https://jobs.lever.co/acme-co"}
    )
    respx_mock.get("https://jobs.lever.co/acme-co").respond(200, html="<h1>Open roles</h1>")
    respx_mock.get(f"{LEVER}/acme-co").respond(200, json=[])
    assert await discover_ats(http, "Acme", "https://acme.example/jobs") == (
        AtsProvider.LEVER,
        "acme-co",
    )


async def test_blocked_careers_url_is_skipped_without_a_request(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    respx_mock.get(f"{ASHBY}/lumen").respond(200, json={"apiVersion": "1", "jobs": []})
    everything_else_misses(respx_mock)

    found = await discover_ats(http, "Lumen", "https://www.linkedin.com/company/lumen/jobs")
    assert found == (AtsProvider.ASHBY, "lumen")
    assert not any("linkedin" in str(call.request.url) for call in respx_mock.calls)


async def test_probes_candidates_in_order(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    hyphenated = respx_mock.get(f"{LEVER}/acme-robotics").respond(200, json=[])
    everything_else_misses(respx_mock)

    assert await discover_ats(http, "Acme Robotics, Inc.") == (AtsProvider.LEVER, "acme-robotics")
    assert hyphenated.called
    assert not any(call.request.url.path.endswith("/acme") for call in respx_mock.calls)


async def test_first_word_guess_needs_the_board_to_name_the_company(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    respx_mock.get(f"{LEVER}/acme").respond(200, json=[])
    respx_mock.get(f"{GREENHOUSE}/acme").respond(200, json={"name": "Acme Foods"})
    everything_else_misses(respx_mock)
    assert await discover_ats(http, "Acme Robotics") is None


async def test_first_word_guess_rejects_a_board_with_a_shorter_name(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    respx_mock.get(f"{GREENHOUSE}/contoso").respond(200, json={"name": "Contoso"})
    everything_else_misses(respx_mock)
    assert await discover_ats(http, "Contoso Analytics") is None


async def test_first_word_guess_with_a_matching_board_name(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    respx_mock.get(f"{GREENHOUSE}/acme").respond(200, json=fixture("greenhouse_board.json"))
    everything_else_misses(respx_mock)
    assert await discover_ats(http, "Acme Robotics") == (AtsProvider.GREENHOUSE, "acme")


async def test_probe_errors_count_as_misses(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    respx_mock.get(f"{GREENHOUSE}/lumen").respond(403)
    respx_mock.get(f"{ASHBY}/lumen").respond(200, json={"jobs": []})
    everything_else_misses(respx_mock)
    assert await discover_ats(http, "Lumen") == (AtsProvider.ASHBY, "lumen")


async def test_a_probe_answered_with_a_web_page_counts_as_a_miss(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    respx_mock.get(f"{GREENHOUSE}/lumen").respond(200, html="<html>Checking your browser</html>")
    respx_mock.get(url__startswith="https://api.smartrecruiters.com/").respond(200, json=[])
    respx_mock.get(f"{ASHBY}/lumen").respond(200, json={"jobs": []})
    respx_mock.route().respond(404)
    assert await discover_ats(http, "Lumen") == (AtsProvider.ASHBY, "lumen")


@pytest.mark.parametrize(
    "careers_url", ["https://acme.example:notaport/careers", "ftp://acme.example/careers"]
)
async def test_unusable_careers_url_falls_back_to_probing(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter, careers_url: str
) -> None:
    respx_mock.get(f"{ASHBY}/lumen").respond(200, json={"jobs": []})
    everything_else_misses(respx_mock)
    assert await discover_ats(http, "Lumen", careers_url) == (AtsProvider.ASHBY, "lumen")
    assert all(call.request.url.host != "acme.example" for call in respx_mock.calls)


@pytest.mark.db
async def test_a_garbled_probe_still_marks_the_company_checked(
    db: AsyncSession, http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    respx_mock.get(f"{GREENHOUSE}/nowhere-labs").respond(200, text="not json")
    everything_else_misses(respx_mock)
    company = await upsert_company(db, "Nowhere Labs")

    assert await discover_company_ats(db, http, company, settings=settings, now=NOW) is None
    assert company.ats_checked_at == NOW


@pytest.mark.db
async def test_discovery_is_cached_on_the_company(
    db: AsyncSession, http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    respx_mock.get(f"{GREENHOUSE}/lumen").respond(200, json={"name": "Lumen"})
    catch_all = everything_else_misses(respx_mock)
    company = await upsert_company(db, "Lumen")

    found = await discover_company_ats(db, http, company, settings=settings, now=NOW)
    assert found == (AtsProvider.GREENHOUSE, "lumen")
    await db.refresh(company)
    assert (company.ats_provider, company.ats_slug, company.ats_checked_at) == (
        AtsProvider.GREENHOUSE,
        "lumen",
        NOW,
    )

    calls = len(respx_mock.calls)
    later = NOW + timedelta(days=30)
    assert await discover_company_ats(db, http, company, settings=settings, now=later) == found
    assert len(respx_mock.calls) == calls
    assert catch_all.called


@pytest.mark.db
async def test_misses_are_not_reprobed_for_a_week(
    db: AsyncSession, http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    everything_else_misses(respx_mock)
    company = await upsert_company(db, "Nowhere Labs")

    assert await discover_company_ats(db, http, company, settings=settings, now=NOW) is None
    assert company.ats_checked_at == NOW
    probed = len(respx_mock.calls)

    soon = NOW + timedelta(days=6)
    assert await discover_company_ats(db, http, company, settings=settings, now=soon) is None
    assert len(respx_mock.calls) == probed

    later = NOW + timedelta(days=8)
    assert await discover_company_ats(db, http, company, settings=settings, now=later) is None
    assert len(respx_mock.calls) == 2 * probed
    assert company.ats_checked_at == later


@pytest.mark.db
async def test_a_known_provider_is_probed_first(
    db: AsyncSession, http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    respx_mock.get(f"{GREENHOUSE}/lumen").respond(200, json={"name": "Lumen"})
    respx_mock.get(f"{ASHBY}/lumen").respond(200, json={"jobs": []})
    everything_else_misses(respx_mock)
    company = await upsert_company(db, "Lumen", ats_provider=AtsProvider.ASHBY)

    found = await discover_company_ats(db, http, company, settings=settings, now=NOW)
    assert found == (AtsProvider.ASHBY, "lumen")
