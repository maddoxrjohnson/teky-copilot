from datetime import UTC, datetime, timedelta

import httpx
import pytest
import respx
import structlog
from sqlalchemy.ext.asyncio import AsyncSession
from structlog.testing import capture_logs

from teky.ats import discover_ats, discover_company_ats, slug_candidates, taleo
from teky.ats.discovery import (
    DiscoveryDeferred,
    career_links,
    careers_pages,
    detect_embedded_ats,
    detect_page_ats,
    known_ats,
    record_discovery,
    slug_variants,
)
from teky.ats.discovery import search as discovery_search
from teky.config import Settings
from teky.db.models import Company
from teky.domain.enums import AtsProvider, JobSource, Workplace
from teky.domain.jobs import JobPosting
from teky.network.brave import BRAVE_URL, SearchDeferred, web_results
from teky.services.jobs import upsert_company
from tests.ats.conftest import fixture, icims_page, oracle_page, sf_page, taleo_page
from tests.fakes import a_budget

GREENHOUSE = "https://boards-api.greenhouse.io/v1/boards"
LEVER = "https://api.lever.co/v0/postings"
ASHBY = "https://api.ashbyhq.com/posting-api/job-board"
NOW = datetime(2026, 10, 20, tzinfo=UTC)


@pytest.fixture(autouse=True)
def fresh_log(monkeypatch: pytest.MonkeyPatch) -> None:
    # configure_logging caches the module's logger on first use, which hides it from
    # capture_logs() once another test has set logging up again.
    monkeypatch.setattr(discovery_search, "log", structlog.get_logger())


def robots_allow_all(respx_mock: respx.MockRouter) -> None:
    respx_mock.get(url__regex=r"/robots\.txt$").respond(404)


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


@pytest.mark.parametrize(
    ("links", "expected"),
    [
        # One link each to two boards.
        (
            ["https://jobs.lever.co/widgetco", "https://boards.greenhouse.io/acme"],
            (AtsProvider.GREENHOUSE, "acme"),
        ),
        (
            ["https://jobs.ashbyhq.com/lumen", "https://jobs.lever.co/widgetco"],
            (AtsProvider.LEVER, "widgetco"),
        ),
        (
            ["https://careers.smartrecruiters.com/Globex", "https://jobs.ashbyhq.com/lumen"],
            (AtsProvider.ASHBY, "lumen"),
        ),
        (
            [
                "https://initech.wd5.myworkdayjobs.com/External",
                "https://careers.smartrecruiters.com/Globex",
            ],
            (AtsProvider.SMARTRECRUITERS, "Globex"),
        ),
        (
            [
                "https://careers-acme.icims.com/jobs/search",
                "https://initech.wd5.myworkdayjobs.com/External",
            ],
            (AtsProvider.WORKDAY, "initech|wd5|External"),
        ),
        (
            [
                "https://acme.taleo.net/careersection/ex/jobsearch.ftl",
                "https://careers-acme.icims.com/jobs/search",
            ],
            (AtsProvider.ICIMS, "careers-acme"),
        ),
        (
            [
                "https://ejis.fa.us6.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX",
                "https://acme.taleo.net/careersection/ex/jobsearch.ftl",
            ],
            (AtsProvider.TALEO, "acme|ex"),
        ),
    ],
)
def test_a_tie_between_two_providers_goes_to_the_one_scanned_for_first(
    links: list[str], expected: tuple[AtsProvider, str]
) -> None:
    for order in (links, links[::-1]):
        html = "".join(f'<a href="{link}">Jobs</a>' for link in order)
        assert detect_embedded_ats(html) == expected


async def test_careers_page_embed_wins(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    robots_allow_all(respx_mock)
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
    robots_allow_all(respx_mock)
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


WORKDAY_CXS = "https://initech.wd5.myworkdayjobs.com/wday/cxs/initech/External/jobs"


def posting(title: str, location: str | None = "Richmond, VA", company: str = "Acme") -> JobPosting:
    return JobPosting(
        company_name=company,
        title=title,
        apply_url="https://mail.example/alert/1",
        source=JobSource.LINKEDIN,
        external_id="1",
        url="https://mail.example/alert/1",
        location=location,
        workplace=Workplace.UNKNOWN,
    )


def greenhouse_jobs(*jobs: tuple[str, str]) -> dict[str, object]:
    return {
        "jobs": [
            {
                "id": 1000 + i,
                "title": title,
                "location": {"name": place},
                "absolute_url": f"https://job-boards.greenhouse.io/x/jobs/{1000 + i}",
                "content": "",
            }
            for i, (title, place) in enumerate(jobs)
        ]
    }


def ashby_jobs(*jobs: tuple[str, str]) -> dict[str, object]:
    return {
        "apiVersion": "1",
        "jobs": [
            {
                "id": f"a{i}",
                "title": title,
                "location": place,
                "jobUrl": f"https://jobs.ashbyhq.com/x/a{i}",
                "descriptionPlain": "",
            }
            for i, (title, place) in enumerate(jobs)
        ],
    }


def workday_page(*jobs: tuple[str, str]) -> dict[str, object]:
    return {
        "total": len(jobs),
        "jobPostings": [
            {
                "title": title,
                "externalPath": f"/job/{place.split(',')[0]}/{title.replace(' ', '-')}_R{i}",
                "locationsText": place,
                "postedOn": "Posted Today",
            }
            for i, (title, place) in enumerate(jobs)
        ],
    }


@pytest.mark.parametrize(
    ("name", "domain", "expected"),
    [
        ("Dominion Power Services", None, ["dominionpower", "dominion-power"]),
        ("AES Group", None, ["aes"]),
        # Already guessed as the first word.
        ("Contoso Group", None, []),
        ("Lumen", None, []),
        ("Acme Robotics", "acme-bots.example", ["acme-bots", "acmebots"]),
        ("Acme Robotics", "www.acmerobotics.example", []),
    ],
)
def test_slug_variants(name: str, domain: str | None, expected: list[str]) -> None:
    assert slug_variants(name, domain) == expected


def test_careers_pages_trust_only_a_known_domain() -> None:
    assert careers_pages("Acme", "acme.example") == [
        ("https://www.acme.example/careers", True),
        ("https://careers.acme.example/", True),
        ("https://jobs.acme.example/", True),
    ]
    guessed = careers_pages("Contoso Group", None)
    assert ("https://www.contosogroup.com/careers", False) in guessed
    assert ("https://www.contoso.com/careers", False) in guessed
    assert all(not own for _, own in guessed)
    # A firm's site goes by its short name; a generic first word says nothing.
    assert ("https://careers.initech.com/", False) in careers_pages("Initech Electronics", None)
    assert ("https://www.data.com/careers", False) not in careers_pages("Data Analytics Corp", None)


def test_career_links_stay_on_the_site_and_put_searches_first() -> None:
    html = """
      <a href="/about">About us</a>
      <a href="/life-at-acme">Life at Acme</a>
      <a href="https://careers.acme.example/teams">Our careers</a>
      <a href="/jobs/search?q=">Search jobs</a>
      <a href="https://www.linkedin.com/company/acme/jobs">Jobs on LinkedIn</a>
      <a href="https://elsewhere.example/jobs">Jobs</a>
    """
    assert career_links(html, "https://www.acme.example/careers") == [
        "https://www.acme.example/jobs/search?q=",
        "https://careers.acme.example/teams",
    ]


@pytest.mark.parametrize(
    ("html", "expected"),
    [
        (
            '<a href="https://acme.wd1.myworkdaysite.com/en-US/recruiting/acme/Careers">',
            (AtsProvider.WORKDAY, "acme|wd1|Careers"),
        ),
        (
            '<a href="https://acme.wd12.myworkdayjobs.com/Acme_Careers/login">Sign in</a>',
            (AtsProvider.WORKDAY, "acme|wd12|Acme_Careers"),
        ),
        ('<a href="https://acme.wd12.myworkdayjobs.com/login">Sign in</a>', None),
    ],
)
def test_detect_workday_links(html: str, expected: tuple[AtsProvider, str] | None) -> None:
    assert detect_embedded_ats(html) == expected


@pytest.mark.parametrize(
    ("html", "expected"),
    [
        (
            '<iframe src="https://careers-acme.icims.com/jobs/search?ss=1&in_iframe=1">',
            (AtsProvider.ICIMS, "careers-acme"),
        ),
        (
            "https://Jobs-Acme.icims.com/jobs/39715/sr-data-engineer/job",
            (AtsProvider.ICIMS, "jobs-acme"),
        ),
        ('<a href="https://www.icims.com/products/">Powered by iCIMS</a>', None),
        ('<script src="https://cdn.icims.com/widget.js"></script>', None),
        ("<p>Questions? support@icims.com</p>", None),
        ('<img src="https://cdn02.icims.com/jobs/logo.png">', None),
        # Only job links name a board; the bare host could be anything iCIMS serves.
        ('<a href="https://careers-acme.icims.com/">Careers</a>', None),
    ],
)
def test_icims_detected_from_careers_url(
    html: str, expected: tuple[AtsProvider, str] | None
) -> None:
    assert detect_embedded_ats(html) == expected


@pytest.mark.parametrize(
    ("page", "tenant"),
    [
        ("cm-detail.html", "jobs-childrensmercykc"),
        ("cm-search-software-engineer.html", "jobs-childrensmercykc"),
        ("commonspirit-detail.html", "careers-commonspirit"),
    ],
)
def test_icims_detected_on_its_own_pages_despite_its_cdn(page: str, tenant: str) -> None:
    assert detect_embedded_ats(icims_page(page)) == (AtsProvider.ICIMS, tenant)


def test_providers_without_a_client_are_not_known_boards() -> None:
    company = Company(name="Acme", ats_provider=AtsProvider.OTHER, ats_slug="acme")
    assert known_ats(company) is None
    icims_company = Company(name="Acme", ats_provider=AtsProvider.ICIMS, ats_slug="careers-acme")
    assert known_ats(icims_company) == (AtsProvider.ICIMS, "careers-acme")


async def test_successfactors_detected_from_careers_page(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    assert detect_page_ats("https://jobs.bcm.edu/", sf_page("bcm-home.html")) == (
        AtsProvider.SUCCESSFACTORS,
        "jobs.bcm.edu",
    )
    # Nothing in the page's own text names its host; only where it was read from does.
    assert detect_embedded_ats(sf_page("ornl-search-all.html")) is None

    robots_allow_all(respx_mock)
    respx_mock.get("https://www.ornl.gov/careers").respond(
        200, html='<h1>Work at ORNL</h1><a href="https://Jobs.ornl.gov/search/">Search jobs</a>'
    )
    search = respx_mock.get("https://jobs.ornl.gov/search/").respond(
        200, html=sf_page("ornl-search-all.html")
    )
    everything_else_misses(respx_mock)

    found = await discover_ats(
        http, "Oak Ridge National Laboratory", "https://www.ornl.gov/careers"
    )
    assert found == (AtsProvider.SUCCESSFACTORS, "jobs.ornl.gov")
    assert search.calls


async def test_a_page_that_only_looks_like_successfactors_is_read_on(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    # Its markers without a career site behind them, as on a page that copied the assets.
    look_alike = '<link href="//rmkcdn.successfactors.com/x/site.css"><script>j2w.init({})</script>'
    robots_allow_all(respx_mock)
    respx_mock.get("https://www.acme.example/careers").respond(
        200,
        html=f'{look_alike}<a href="https://www.acme.example/careers/search">Search jobs</a>',
    )
    respx_mock.get("https://www.acme.example/careers/search").respond(
        200, html='<a href="https://jobs.lever.co/acme-co/1">Apply</a>'
    )
    respx_mock.get(f"{LEVER}/acme-co").respond(200, json=[])
    respx_mock.get("https://www.initech.example/careers").respond(
        200,
        html=f'{look_alike}<script src="https://boards.greenhouse.io/embed/job_board/js?for=initech"></script>',
    )
    respx_mock.get(f"{GREENHOUSE}/initech").respond(200, json={"name": "Initech"})
    everything_else_misses(respx_mock)

    assert await discover_ats(http, "Acme", "https://www.acme.example/careers") == (
        AtsProvider.LEVER,
        "acme-co",
    )
    assert await discover_ats(http, "Initech", "https://www.initech.example/careers") == (
        AtsProvider.GREENHOUSE,
        "initech",
    )


async def test_successfactors_is_not_guessed_from_a_name(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    respx_mock.get(f"{ASHBY}/lumen").respond(200, json={"apiVersion": "1", "jobs": []})
    everything_else_misses(respx_mock)

    assert await discover_ats(http, "Lumen") == (AtsProvider.ASHBY, "lumen")
    assert not any("/search/" in call.request.url.path for call in respx_mock.calls)


async def test_successfactors_hosted_site_not_detected(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    hosted = "https://career4.successfactors.com/career?company=acme"
    # The vendor's own hosts aren't a customer's board, whatever their pages load.
    assert detect_page_ats(hosted, sf_page("ornl-search-all.html")) is None
    assert (
        detect_page_ats(
            "https://performancemanager4.successfactors.com/sf/careers", sf_page("bcm-home.html")
        )
        is None
    )
    linking = f'<a href="{hosted}">Search jobs</a>'
    assert detect_page_ats("https://www.acme.example/careers", linking) is None

    respx_mock.get("https://career4.successfactors.com/robots.txt").respond(
        200, text=sf_page("career8-robots.txt")
    )
    career = respx_mock.get("https://career4.successfactors.com/career")
    everything_else_misses(respx_mock)

    assert await discover_ats(http, "Acme Health", hosted) is None
    assert not career.calls


@pytest.mark.parametrize(
    ("html", "expected"),
    [
        (
            "https://texashealth.taleo.net/careersection/ex3/jobsearch.ftl?lang=en",
            (AtsProvider.TALEO, "texashealth|ex3"),
        ),
        (
            '<a href="https://Textron.taleo.net/careersection/textron/jobdetail.ftl?job=343159">',
            (AtsProvider.TALEO, "textron|textron"),
        ),
        (
            "https://uhg.taleo.net/careersection/10000/moresearch.ftl",
            (AtsProvider.TALEO, "uhg|10000"),
        ),
        # Not career sections: the search API, the sign-in, shared scripts, the staff side.
        ("https://texashealth.taleo.net/careersection/rest/jobboard/searchjobs?lang=en", None),
        ("https://texashealth.taleo.net/careersection/iam/accessmanagement/login.jsf", None),
        ("https://texashealth.taleo.net/careersection/2026PRD.1.5.11.3.0/js/common/x.js", None),
        ('<a href="https://texashealth.taleo.net/">Careers</a>', None),
        ("https://texashealth.taleo.net/smartorg/iam/accessmanagement/login.jsf", None),
        # Taleo Business Edition is another product with other pages.
        ("https://chp.tbe.taleo.net/chp01/ats/careers/jobSearch.jsp?org=ACME&cws=1", None),
        ("https://chp.tbe.taleo.net/careersection/ex/jobsearch.ftl", None),
        ("<p>Powered by taleo.net</p>", None),
    ],
)
def test_taleo_detected_from_careers_url(
    html: str, expected: tuple[AtsProvider, str] | None
) -> None:
    assert detect_embedded_ats(html) == expected


def test_taleo_detected_from_a_sign_in_link_and_its_own_pages() -> None:
    # The employer's careers page links only to the sign-in, with the section percent-encoded.
    assert detect_embedded_ats(taleo_page("thr-careers-link.html")) == (
        AtsProvider.TALEO,
        "texashealth|ex3",
    )
    for page, url, slug in (
        (
            "thr-detail.html",
            "https://texashealth.taleo.net/careersection/ex3/jobdetail.ftl?job=709609",
            "texashealth|ex3",
        ),
        (
            "textron-jobsearch.html",
            "https://textron.taleo.net/careersection/textron/jobsearch.ftl",
            "textron|textron",
        ),
    ):
        assert detect_page_ats(url, taleo_page(page)) == (AtsProvider.TALEO, slug)


async def test_taleo_discovered_from_careers_page(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    robots_allow_all(respx_mock)
    respx_mock.get("https://jobs.texashealth.org/").respond(
        200, html=f"<h1>Careers</h1>{taleo_page('thr-careers-link.html')}"
    )
    section = respx_mock.get("https://texashealth.taleo.net/careersection/ex3/jobsearch.ftl")
    section.respond(200, html=taleo_page("thr-jobsearch.html"))
    everything_else_misses(respx_mock)

    found = await discover_ats(http, "Texas Health Resources", "https://jobs.texashealth.org/")

    assert found == (AtsProvider.TALEO, "texashealth|ex3")
    assert section.calls
    company = Company(name="Acme", ats_provider=AtsProvider.TALEO, ats_slug="texashealth|ex3")
    assert known_ats(company) == (AtsProvider.TALEO, "texashealth|ex3")


async def test_taleo_section_that_does_not_list_is_not_discovered(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    robots_allow_all(respx_mock)
    respx_mock.get("https://www.acme.example/careers").respond(
        200,
        html='<a href="https://acme.taleo.net/careersection/external/jobsearch.ftl">Jobs</a>',
    )
    respx_mock.get("https://acme.taleo.net/careersection/external/jobsearch.ftl").respond(
        302, headers={"location": "/careersection/external/mysubmissions.ftl?lang=en"}
    )
    sign_in = respx_mock.get("https://acme.taleo.net/careersection/external/mysubmissions.ftl")
    everything_else_misses(respx_mock)

    assert await discover_ats(http, "Zzyzx", "https://www.acme.example/careers") is None
    assert not sign_in.calls


async def test_taleo_section_that_stops_listing_mid_discovery_is_a_miss(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    robots_allow_all(respx_mock)
    # It answers the probe, then sends the search for a posting elsewhere.
    respx_mock.get("https://texashealth.taleo.net/careersection/ex3/jobsearch.ftl").mock(
        side_effect=[
            httpx.Response(200, html=taleo_page("thr-jobsearch.html")),
            httpx.Response(302, headers={"location": "https://careers.acme.example/"}),
        ]
    )
    everything_else_misses(respx_mock)

    async def search(query: str) -> list[str]:
        return ["https://texashealth.taleo.net/careersection/ex3/jobdetail.ftl?job=26012027"]

    alert = posting("Systems Support Specialist", company="Texas Health Resources")
    await discover_ats(http, "Texas Health Resources", postings=[alert], web_search=search)
    assert respx_mock.calls.last.request.url.host == "texashealth.taleo.net"


async def test_taleo_and_oracle_are_not_guessed_from_a_name(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    respx_mock.get(f"{ASHBY}/lumen").respond(200, json={"apiVersion": "1", "jobs": []})
    everything_else_misses(respx_mock)

    assert await discover_ats(http, "Lumen") == (AtsProvider.ASHBY, "lumen")
    hosts = [call.request.url.host for call in respx_mock.calls]
    assert not any("taleo.net" in host or "oraclecloud.com" in host for host in hosts)


ORACLE_CHUBB = "fa-ewgu-saasfaprod1.fa.ocs.oraclecloud.com"
ORACLE_SITES = "/hcmUI/CandidateExperience/en/sites"


@pytest.mark.parametrize(
    ("html", "expected"),
    [
        (
            f"https://{ORACLE_CHUBB}{ORACLE_SITES}/CX_2001",
            (AtsProvider.ORACLE, f"{ORACLE_CHUBB}|CX_2001"),
        ),
        (
            f"https://{ORACLE_CHUBB}{ORACLE_SITES}/CX_2001/job/38488/?utm_medium=jobshare",
            (AtsProvider.ORACLE, f"{ORACLE_CHUBB}|CX_2001"),
        ),
        (
            f'<a href="https://{ORACLE_CHUBB}{ORACLE_SITES}/CX_2001/requisitions?keyword=x">',
            (AtsProvider.ORACLE, f"{ORACLE_CHUBB}|CX_2001"),
        ),
        (
            "https://EJIS.fa.us6.oraclecloud.com/hcmUI/CandidateExperience/fr-CA/sites/CX/jobs",
            (AtsProvider.ORACLE, "ejis.fa.us6.oraclecloud.com|CX"),
        ),
        (
            "https://eimy.fa.us6.oraclecloud.com:443/hcmUI/CandidateExperience/en/sites/CX_1?x=1",
            (AtsProvider.ORACLE, "eimy.fa.us6.oraclecloud.com|CX_1"),
        ),
        (
            "https://acme.example/out?to=https%3A%2F%2Fejis.fa.us6.oraclecloud.com%2FhcmUI"
            "%2FCandidateExperience%2Fen%2Fsites%2FCX",
            (AtsProvider.ORACLE, "ejis.fa.us6.oraclecloud.com|CX"),
        ),
        (
            '{"url":"https:\\/\\/ejis.fa.us6.oraclecloud.com\\/hcmUI\\/CandidateExperience'
            '\\/en\\/sites\\/CX_1001\\/job\\/7"}',
            (AtsProvider.ORACLE, "ejis.fa.us6.oraclecloud.com|CX_1001"),
        ),
        # Not career sites: the API, the images, the host alone, someone else's host.
        (f"https://{ORACLE_CHUBB}/hcmRestApi/resources/latest/recruitingCEJobRequisitions", None),
        (f"https://{ORACLE_CHUBB}:443/hcmRestApi/CandidateExperience/images?imageId=5B", None),
        (f"https://{ORACLE_CHUBB}/hcmUI/CandidateExperience/", None),
        (f'<a href="https://{ORACLE_CHUBB}/">Careers</a>', None),
        (
            "https://ejis.fa.us6.oraclecloud.com.evil.com/hcmUI/CandidateExperience/en/sites/CX",
            None,
        ),
        ("https://evil.com/hcmUI/CandidateExperience/en/sites/CX", None),
        ("https://oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX", None),
        ("<p>Powered by oraclecloud.com</p>", None),
    ],
)
def test_oracle_detected_from_careers_url(
    html: str, expected: tuple[AtsProvider, str] | None
) -> None:
    assert detect_embedded_ats(html) == expected


def test_oracle_detected_from_page_text_and_its_own_pages() -> None:
    careers = (
        "<h1>Careers</h1><p>Join us.</p>"
        f'<a href="https://{ORACLE_CHUBB}{ORACLE_SITES}/CX_2001/requisitions">Search jobs</a>'
        f'<a href="https://{ORACLE_CHUBB}{ORACLE_SITES}/CX_2001/job/38488">Featured</a>'
    )
    assert detect_page_ats("https://careers.acme.example/", careers) == (
        AtsProvider.ORACLE,
        f"{ORACLE_CHUBB}|CX_2001",
    )
    # Its own pages name only the host of their API; where they were read from says the rest.
    for page, url, slug in (
        (
            "chubb-job.html",
            f"https://{ORACLE_CHUBB}{ORACLE_SITES}/CX_2001/job/37371",
            f"{ORACLE_CHUBB}|CX_2001",
        ),
        (
            "sinai-site.html",
            f"https://ejis.fa.us6.oraclecloud.com{ORACLE_SITES}/CX",
            "ejis.fa.us6.oraclecloud.com|CX",
        ),
    ):
        assert detect_page_ats(url, oracle_page(page)) == (AtsProvider.ORACLE, slug)


ORACLE_OWN = "eeho.fa.us2.oraclecloud.com"


@pytest.mark.parametrize(
    ("url", "page"),
    [
        # The employer's own domain in front of the site: no address on the page names it.
        ("https://careers.oracle.com/en/sites/jobsearch", "oracle-vanity-site.html"),
        ("https://careers.oracle.com/en/sites/jobsearch/job/344708", "oracle-vanity-job.html"),
        # The pod's address with the site's name where its number goes.
        (f"https://{ORACLE_OWN}{ORACLE_SITES}/jobsearch", "oracle-site-by-name.html"),
    ],
)
def test_oracle_page_names_its_own_pod_and_site_number(url: str, page: str) -> None:
    assert detect_page_ats(url, oracle_page(page)) == (
        AtsProvider.ORACLE,
        f"{ORACLE_OWN}|CX_45001",
    )


@pytest.mark.parametrize(
    "tag",
    [
        '<base data-apibaseurl="https://eeho.fa.us2.oraclecloud.com.evil.com:443"'
        ' data-sitenumber="CX_1"/>',
        '<base data-apibaseurl="https://acme.example:443" data-sitenumber="CX_1"/>',
        '<base data-apibaseurl="https://eeho.fa.us2.oraclecloud.com:443" data-sitenumber=""/>',
        '<base data-apibaseurl="https://eeho.fa.us2.oraclecloud.com:443"/>'
        '<div data-sitenumber="CX_1"></div>',
    ],
)
def test_oracle_page_tag_needs_an_oracle_host_and_a_site_number(tag: str) -> None:
    assert detect_page_ats("https://careers.acme.example/en/sites/jobs", tag) is None


def test_oracle_page_tag_outvotes_other_boards_linked_from_the_page() -> None:
    page = oracle_page("oracle-vanity-site.html") + (
        '<a href="https://boards.greenhouse.io/acme">A</a>'
        '<a href="https://boards.greenhouse.io/acme/jobs/1">B</a>'
    )
    assert detect_page_ats("https://careers.oracle.com/en/sites/jobsearch", page) == (
        AtsProvider.ORACLE,
        f"{ORACLE_OWN}|CX_45001",
    )


def test_oracle_page_tag_reads_either_attribute_order() -> None:
    tag = "<base data-sitenumber='CX_1' href='/x' data-apibaseurl='https://EIMY.fa.us6.oraclecloud.com'>"
    assert detect_page_ats("https://careers.acme.example/", tag) == (
        AtsProvider.ORACLE,
        "eimy.fa.us6.oraclecloud.com|CX_1",
    )


async def test_a_trimmed_name_counts_when_its_board_lists_the_posting(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    respx_mock.get(f"{GREENHOUSE}/contoso").respond(200, json={"name": "Contoso"})
    respx_mock.get(f"{GREENHOUSE}/contoso/jobs").respond(
        200, json=greenhouse_jobs(("Data Engineer II", "Richmond, VA"))
    )
    everything_else_misses(respx_mock)

    alert = posting("Data Engineer II", company="Contoso Group")
    found = await discover_ats(http, "Contoso Group", postings=[alert])
    assert found == (AtsProvider.GREENHOUSE, "contoso")


async def test_a_trimmed_name_listing_the_title_elsewhere_is_someone_else(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    # Same title, but another company's board: it hires in another state.
    respx_mock.get(f"{GREENHOUSE}/contoso").respond(200, json={"name": "Contoso"})
    respx_mock.get(f"{GREENHOUSE}/contoso/jobs").respond(
        200, json=greenhouse_jobs(("Software Engineer", "Austin, TX"))
    )
    everything_else_misses(respx_mock)

    alert = posting("Software Engineer", company="Contoso Group")
    assert await discover_ats(http, "Contoso Group", postings=[alert]) is None


@pytest.mark.parametrize(
    ("theirs", "ours"),
    [
        # Both remote, or merely in the same state, says nothing about whose board it is.
        ("Remote", "Remote"),
        ("Norfolk, VA", "Richmond, VA"),
    ],
)
async def test_a_common_title_on_a_board_not_named_for_the_company_needs_its_city(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter, theirs: str, ours: str
) -> None:
    respx_mock.get(f"{GREENHOUSE}/apex").respond(200, json={"name": "Apex"})
    respx_mock.get(f"{GREENHOUSE}/apex/jobs").respond(
        200, json=greenhouse_jobs(("Software Engineer", theirs))
    )
    everything_else_misses(respx_mock)

    alert = posting("Software Engineer", ours, company="Apex Group")
    assert await discover_ats(http, "Apex Group", postings=[alert]) is None


async def test_without_postings_a_trimmed_name_must_name_the_company(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    respx_mock.get(f"{GREENHOUSE}/contoso").respond(200, json={"name": "Contoso"})
    everything_else_misses(respx_mock)
    assert await discover_ats(http, "Contoso Group") is None


async def test_the_board_listing_the_posting_beats_one_that_shares_the_name(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    # Two companies called Lumen; only one of them is hiring for the alert's job.
    respx_mock.get(f"{GREENHOUSE}/lumen").respond(200, json={"name": "Lumen"})
    respx_mock.get(f"{GREENHOUSE}/lumen/jobs").respond(
        200, json=greenhouse_jobs(("VP, Corporate Travel", "London, UK"))
    )
    respx_mock.get(f"{ASHBY}/lumen").respond(
        200, json=ashby_jobs(("Software Engineering Intern", "McLean, VA"))
    )
    everything_else_misses(respx_mock)

    alert = posting("Software Engineering Intern", "McLean, VA", company="Lumen")
    assert await discover_ats(http, "Lumen", postings=[alert]) == (AtsProvider.ASHBY, "lumen")


async def test_when_no_board_lists_the_posting_the_one_hiring_nearby_wins(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    respx_mock.get(f"{GREENHOUSE}/lumen").respond(200, json={"name": "Lumen"})
    respx_mock.get(f"{GREENHOUSE}/lumen/jobs").respond(
        200, json=greenhouse_jobs(("VP, Corporate Travel", "London, UK"))
    )
    respx_mock.get(f"{ASHBY}/lumen").respond(
        200, json=ashby_jobs(("Account Executive", "McLean, VA"))
    )
    everything_else_misses(respx_mock)

    alert = posting("Software Engineering Intern", "McLean, VA", company="Lumen")
    assert await discover_ats(http, "Lumen", postings=[alert]) == (AtsProvider.ASHBY, "lumen")


async def test_an_empty_board_under_the_name_is_not_a_company_with_postings(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    # A company hiring elsewhere isn't using a board that lists nothing at all.
    respx_mock.get(f"{GREENHOUSE}/lumen").respond(200, json={"name": "Lumen"})
    respx_mock.get(f"{GREENHOUSE}/lumen/jobs").respond(200, json={"jobs": []})
    everything_else_misses(respx_mock)

    alert = posting("Software Engineering Intern", "McLean, VA", company="Lumen")
    assert await discover_ats(http, "Lumen", postings=[alert]) is None


async def test_a_board_whose_listing_failed_to_load_is_still_kept(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    respx_mock.get(f"{GREENHOUSE}/lumen").respond(200, json={"name": "Lumen"})
    respx_mock.get(f"{GREENHOUSE}/lumen/jobs").respond(503)
    everything_else_misses(respx_mock)

    alert = posting("Software Engineering Intern", "McLean, VA", company="Lumen")
    found = await discover_ats(http, "Lumen", postings=[alert])
    assert found == (AtsProvider.GREENHOUSE, "lumen")


async def test_a_searched_board_without_the_title_is_still_the_companys(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    # Workday is only searched for the posting's title, so finding nothing says little.
    robots_allow_all(respx_mock)
    respx_mock.get("https://www.initech.com/careers").respond(
        200,
        html='<a href="https://initech.wd5.myworkdayjobs.com/en-US/External/job/X_R1">Apply</a>',
    )
    respx_mock.post(WORKDAY_CXS).respond(200, json={"total": 0, "jobPostings": []})
    everything_else_misses(respx_mock)

    alert = posting("Data Analyst", company="Initech")
    found = await discover_ats(http, "Initech", postings=[alert])
    assert found == (AtsProvider.WORKDAY, "initech|wd5|External")


async def test_a_guessed_careers_site_leads_to_workday(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    robots_allow_all(respx_mock)
    respx_mock.get("https://www.initech.com/careers").respond(
        200, html='<h1>Careers at Initech</h1><a href="/careers/search">Search all jobs</a>'
    )
    respx_mock.get("https://www.initech.com/careers/search").respond(
        200,
        html='<a href="https://initech.wd5.myworkdayjobs.com/en-US/External/job/X_R1">Apply</a>',
    )
    search = respx_mock.post(WORKDAY_CXS).respond(
        200, json=workday_page(("Data Analyst", "Richmond, VA"))
    )
    everything_else_misses(respx_mock)

    alert = posting("Data Analyst", company="Initech")
    found = await discover_ats(http, "Initech", postings=[alert])
    assert found == (AtsProvider.WORKDAY, "initech|wd5|External")
    assert any(b"Data Analyst" in call.request.content for call in search.calls)


async def test_a_workday_board_behind_a_rate_limit_defers_discovery(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    robots_allow_all(respx_mock)
    respx_mock.get("https://www.initech.com/careers").respond(
        200, html='<h1>Careers at Initech</h1><a href="/careers/search">Search all jobs</a>'
    )
    respx_mock.get("https://www.initech.com/careers/search").respond(
        200,
        html='<a href="https://initech.wd5.myworkdayjobs.com/en-US/External/job/X_R1">Apply</a>',
    )
    respx_mock.post(WORKDAY_CXS).respond(429)
    everything_else_misses(respx_mock)

    # Not finding the board is not the same as there being none.
    alert = posting("Data Analyst", company="Initech")
    with pytest.raises(DiscoveryDeferred):
        await discover_ats(http, "Initech", postings=[alert])


async def test_a_board_found_anyway_is_kept_when_a_workday_link_was_refused(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    robots_allow_all(respx_mock)
    respx_mock.get("https://www.initech.com/careers").respond(
        200,
        html='<a href="https://initech.wd5.myworkdayjobs.com/en-US/External/job/X_R1">Apply</a>',
    )
    respx_mock.post(WORKDAY_CXS).respond(429)
    respx_mock.get(f"{GREENHOUSE}/zylo").respond(200, json={"name": "Zylo Inc"})
    respx_mock.get(f"{GREENHOUSE}/zylo/jobs").respond(
        200, json=greenhouse_jobs(("Data Analyst", "Richmond, VA"))
    )
    everything_else_misses(respx_mock)

    async def search(query: str) -> list[str]:
        return ["https://job-boards.greenhouse.io/zylo/jobs/4471"]

    alert = posting("Data Analyst", company="Initech")
    found = await discover_ats(http, "Initech", postings=[alert], web_search=search)
    assert found == (AtsProvider.GREENHOUSE, "zylo")


async def test_a_phenom_site_is_read_from_its_search_page(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    robots_allow_all(respx_mock)
    respx_mock.get("https://www.initech.com/careers").respond(
        301, headers={"Location": "https://careers.initech.com/us/en"}
    )
    respx_mock.get("https://careers.initech.com/us/en").respond(
        200, html='<script src="https://cdn.phenompeople.com/CareerConnectResources/x.js"></script>'
    )
    respx_mock.get("https://careers.initech.com/us/en/search-results").respond(
        200,
        html='<script>phApp.ddo = {"applyUrl":"https:\\/\\/initech.wd5.myworkdayjobs.com'
        '\\/External\\/job\\/Richmond-VA\\/Data-Analyst_R1\\/apply"}</script>',
    )
    respx_mock.post(WORKDAY_CXS).respond(200, json=workday_page(("Data Analyst", "Richmond, VA")))
    everything_else_misses(respx_mock)

    alert = posting("Data Analyst", company="Initech")
    found = await discover_ats(http, "Initech", postings=[alert])
    assert found == (AtsProvider.WORKDAY, "initech|wd5|External")


async def test_a_firms_short_name_leads_to_its_careers_site(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    robots_allow_all(respx_mock)
    respx_mock.get("https://careers.initech.com/").respond(
        303, headers={"Location": "https://careers.initech.com/us/en"}
    )
    respx_mock.get("https://careers.initech.com/us/en").respond(
        200, html='<a href="https://initech.wd5.myworkdayjobs.com/en-US/External/">Jobs</a>'
    )
    respx_mock.post(WORKDAY_CXS).respond(200, json=workday_page(("Data Analyst", "Richmond, VA")))
    everything_else_misses(respx_mock)

    name = "Initech Electronics, Inc."
    found = await discover_ats(http, name, postings=[posting("Data Analyst", company=name)])
    assert found == (AtsProvider.WORKDAY, "initech|wd5|External")


async def test_another_firms_site_under_the_first_word_is_not_taken_for_ours(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    # Initech Dental isn't Initech, so Initech's board has to list one of its postings.
    robots_allow_all(respx_mock)
    respx_mock.get("https://www.initech.com/careers").respond(
        200, html='<a href="https://initech.wd5.myworkdayjobs.com/en-US/External/">Jobs</a>'
    )
    respx_mock.post(WORKDAY_CXS).respond(200, json=workday_page(("Accountant", "Seattle, WA")))
    everything_else_misses(respx_mock)

    name = "Initech Dental"
    found = await discover_ats(http, name, postings=[posting("Data Analyst", company=name)])
    assert found is None


async def test_a_firms_known_alias_leads_to_its_careers_site(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    robots_allow_all(respx_mock)
    respx_mock.get("https://careers.boozallen.com/").respond(
        302, headers={"Location": "https://www.boozallen.com/careers.html"}
    )
    respx_mock.get("https://www.boozallen.com/careers.html").respond(
        200, html='<a href="https://bah.wd1.myworkdayjobs.com/BAH_Jobs">Returning Applicants</a>'
    )
    respx_mock.post("https://bah.wd1.myworkdayjobs.com/wday/cxs/bah/BAH_Jobs/jobs").respond(
        200, json=workday_page(("Data Analyst", "Richmond, VA"))
    )
    everything_else_misses(respx_mock)

    name = "Booz Allen Hamilton"
    found = await discover_ats(http, name, postings=[posting("Data Analyst", company=name)])
    assert found == (AtsProvider.WORKDAY, "bah|wd1|BAH_Jobs")


async def test_workday_on_a_guessed_site_has_to_be_the_companys_tenant(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    # www.contosogroup.com turned out to be another company, running its own Workday.
    robots_allow_all(respx_mock)
    respx_mock.get("https://www.contosogroup.com/careers").respond(
        200, html='<a href="https://fabrikam.wd1.myworkdayjobs.com/Careers">Jobs</a>'
    )
    tenant = respx_mock.post(
        "https://fabrikam.wd1.myworkdayjobs.com/wday/cxs/fabrikam/Careers/jobs"
    ).respond(200, json=workday_page(("Accountant", "Dallas, TX")))
    everything_else_misses(respx_mock)

    alert = posting("Data Analyst", company="Contoso Group")
    assert await discover_ats(http, "Contoso Group", postings=[alert]) is None
    assert tenant.called


async def test_without_postings_a_guessed_careers_site_is_left_alone(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    robots_allow_all(respx_mock)
    site = respx_mock.get("https://www.contosogroup.com/careers").respond(
        200, html='<a href="https://contoso.wd1.myworkdayjobs.com/Careers">Jobs</a>'
    )
    everything_else_misses(respx_mock)

    assert await discover_ats(http, "Contoso Group") is None
    assert not site.called


async def test_a_known_domain_is_trusted(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    robots_allow_all(respx_mock)
    respx_mock.get("https://www.fabrikam.example/careers").respond(
        200, html='<a href="https://fabrikam.wd1.myworkdayjobs.com/Careers">Jobs</a>'
    )
    respx_mock.post(
        "https://fabrikam.wd1.myworkdayjobs.com/wday/cxs/fabrikam/Careers/jobs"
    ).respond(200, json=workday_page(("Accountant", "Dallas, TX")))
    everything_else_misses(respx_mock)

    found = await discover_ats(http, "Contoso Group", domain="fabrikam.example")
    assert found == (AtsProvider.WORKDAY, "fabrikam|wd1|Careers")


async def test_a_workday_site_that_does_not_exist_is_a_miss(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    robots_allow_all(respx_mock)
    respx_mock.get("https://www.initech.com/careers").respond(
        200, html='<a href="https://initech.wd5.myworkdayjobs.com/External">Jobs</a>'
    )
    respx_mock.post(WORKDAY_CXS).respond(404, json={"errorCode": "S21", "httpStatus": 404})
    everything_else_misses(respx_mock)
    assert await discover_ats(http, "Initech") is None


async def test_careers_pages_honor_robots_txt(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    respx_mock.get("https://www.initech.com/robots.txt").respond(
        200, text="User-agent: *\nDisallow: /careers\n"
    )
    page = respx_mock.get("https://www.initech.com/careers").respond(200, html="<h1>Jobs</h1>")
    robots_allow_all(respx_mock)
    everything_else_misses(respx_mock)

    assert await discover_ats(http, "Initech") is None
    assert not page.called


async def test_a_web_search_finds_a_board_no_guess_leads_to(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    robots_allow_all(respx_mock)
    respx_mock.get(f"{GREENHOUSE}/zylo").respond(200, json={"name": "Zylo Inc"})
    respx_mock.get(f"{GREENHOUSE}/zylo/jobs").respond(
        200, json=greenhouse_jobs(("Junior Software Engineer", "Richmond, VA"))
    )
    everything_else_misses(respx_mock)
    queries: list[str] = []

    async def search(query: str) -> list[str]:
        queries.append(query)
        return [
            "https://www.example-news.com/zylo-raises",
            "https://job-boards.greenhouse.io/zylo/jobs/4471",
        ]

    alert = posting("Junior Software Engineer", company="Kareer Basycs")
    with capture_logs() as logs:
        found = await discover_ats(http, "Kareer Basycs", postings=[alert], web_search=search)

    assert found == (AtsProvider.GREENHOUSE, "zylo")
    # Each paid search is logged with what it linked, so its worth can be counted.
    [searched] = [e for e in logs if e["event"] == "ats.web_search"]
    assert searched | {"log_level": None} == {
        "event": "ats.web_search",
        "log_level": None,
        "company": "Kareer Basycs",
        "results": 2,
        "linked": "greenhouse:zylo",
    }
    [query] = queries
    assert query.startswith('"Junior Software Engineer" "Kareer Basycs" (site:greenhouse.io OR')


@pytest.mark.parametrize("failure", ["refused", 402, 429, 503])
async def test_a_refused_or_failed_web_search_defers_discovery(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter, failure: str | int
) -> None:
    robots_allow_all(respx_mock)
    brave = respx_mock.get(BRAVE_URL).respond(failure if isinstance(failure, int) else 200)
    everything_else_misses(respx_mock)
    budget = a_budget(per_day=0 if failure == "refused" else 5)

    async def search(query: str) -> list[str]:
        return [r["url"] for r in await web_results(http, "key", query, budget=budget)]

    alert = posting("Junior Software Engineer", company="Kareer Basycs")
    # No board was found and the search never answered: that is no proof of there being none.
    with pytest.raises(DiscoveryDeferred):
        await discover_ats(http, "Kareer Basycs", postings=[alert], web_search=search)

    assert brave.called is (failure != "refused")


async def test_a_deferred_web_search_still_returns_a_board_found_without_a_posting(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    robots_allow_all(respx_mock)
    respx_mock.get(f"{GREENHOUSE}/zylo").respond(200, json={"name": "Zylo Inc"})
    respx_mock.get(f"{GREENHOUSE}/zylo/jobs").respond(
        200, json=greenhouse_jobs(("Staff Engineer", "Richmond, VA"))
    )
    everything_else_misses(respx_mock)

    async def search(query: str) -> list[str]:
        raise SearchDeferred(query)

    alert = posting("Junior Software Engineer", company="Zylo")
    found = await discover_ats(http, "Zylo", postings=[alert], web_search=search)

    assert found == (AtsProvider.GREENHOUSE, "zylo")


async def test_a_searched_board_that_doesnt_list_the_job_is_ignored(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    robots_allow_all(respx_mock)
    respx_mock.get(f"{GREENHOUSE}/zylo").respond(200, json={"name": "Zylo Inc"})
    respx_mock.get(f"{GREENHOUSE}/zylo/jobs").respond(
        200, json=greenhouse_jobs(("Staff Engineer", "Richmond, VA"))
    )
    everything_else_misses(respx_mock)

    async def search(query: str) -> list[str]:
        return ["https://job-boards.greenhouse.io/zylo/jobs/4471"]

    alert = posting("Junior Software Engineer", company="Kareer Basycs")
    with capture_logs() as logs:
        found = await discover_ats(http, "Kareer Basycs", postings=[alert], web_search=search)

    assert found is None
    [searched] = [e for e in logs if e["event"] == "ats.web_search"]
    assert (searched["results"], searched["linked"]) == (1, None)


async def test_no_web_search_without_a_posting_to_look_for(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    everything_else_misses(respx_mock)

    async def search(query: str) -> list[str]:
        raise AssertionError("searched without a posting")

    assert await discover_ats(http, "Kareer Basycs", web_search=search) is None


def test_record_discovery_watches_found_board() -> None:
    company = Company(name="Lumen", normalized_name="lumen")
    record_discovery(company, (AtsProvider.GREENHOUSE, "lumen"), NOW)
    assert company.watched is True
    assert company.watch_source == "discovered"

    missed = Company(name="Kareer", normalized_name="kareer", watched=False)
    record_discovery(missed, None, NOW)
    assert missed.watched is False
    assert missed.watch_source is None


def test_record_discovery_keeps_user_unwatch() -> None:
    company = Company(name="Lumen", normalized_name="lumen", watched=False, watch_source="user")
    record_discovery(company, (AtsProvider.GREENHOUSE, "lumen"), NOW)
    assert company.ats_slug == "lumen"
    assert company.watched is False
    assert company.watch_source == "user"


def test_record_discovery_keeps_user_watch_source() -> None:
    company = Company(name="Lumen", normalized_name="lumen", watched=True, watch_source="user")
    record_discovery(company, (AtsProvider.GREENHOUSE, "lumen"), NOW)
    assert company.watched is True
    assert company.watch_source == "user"


async def test_a_taleo_board_is_read_through_one_site_per_discovery(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    host = "https://texashealth.taleo.net"
    robots = respx_mock.get(f"{host}/robots.txt").respond(404)
    section = respx_mock.get(f"{host}/careersection/ex3/jobsearch.ftl")
    section.respond(200, html=taleo_page("thr-jobsearch.html"))
    searches = respx_mock.post(f"{host}/careersection/rest/jobboard/searchjobs")
    searches.respond(200, json=fixture("taleo/thr-search-all.json"))
    robots_allow_all(respx_mock)
    everything_else_misses(respx_mock)

    async def search(query: str) -> list[str]:
        return [f"{host}/careersection/ex3/jobdetail.ftl?job=26012027"]

    alerts = [
        posting(title, "Arlington, TX", company="Texas Health Resources")
        for title in (
            "Talent Management Systems Support Specialist - LMS",
            "Housekeeper PRN",
            "Speech Language Pathologist - PRN",
        )
    ]
    found = await discover_ats(http, "Zzyzx Health", postings=alerts, web_search=search)

    assert found == (AtsProvider.TALEO, "texashealth|ex3")
    assert searches.call_count == 3 * taleo.MAX_PAGES
    # The probe and the three searches share the board's robots.txt and its section page.
    assert robots.call_count == 1
    assert section.call_count == 1
