from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
import respx
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from teky.ats.base import Board
from teky.config import Settings
from teky.db.models import Company
from teky.domain.enums import AtsProvider
from teky.preferences import Preferences
from teky.services import watchlist
from teky.services.company_lists import LIST_SOURCE, ListedFirm, sync_company_lists
from teky.services.jobs import upsert_company
from teky.services.watchlist import (
    name_from_url,
    search_for_boards,
    sync_preference_companies,
    watch_company,
    watch_searched_boards,
)
from tests.api.test_watchlist import mock_greenhouse_board

pytestmark = pytest.mark.db


@pytest.mark.parametrize(
    ("url", "name"),
    [
        ("https://www.acme.example/careers", "Acme"),
        ("https://careers.globex.example/", "Globex"),
        ("https://boards.greenhouse.io/acme-robotics", "Acme Robotics"),
        ("https://jobs.lever.co/initech", "Initech"),
        ("https://acme.bamboohr.com/careers", "Acme"),
        ("https://apply.workable.com/acme/", "Acme"),
        ("https://careers-acme.icims.com/jobs/search", "Acme"),
        ("https://jobs-globex.icims.com/", "Globex"),
        ("https://jobs.jobvite.com/initech/jobs", "Initech"),
        ("https://acme.taleo.net/careersection/2/jobsearch.ftl", "Acme"),
        ("https://career5.successfactors.com/career?company=acme", "Acme"),
        ("https://acme.wd5.myworkdayjobs.com/External", "Acme"),
        ("https://job-boards.greenhouse.io/acme/jobs/1", "Acme"),
        ("https://jobs.ashbyhq.com/acme-robotics", "Acme Robotics"),
        ("https://careers.smartrecruiters.com/Initech", "Initech"),
    ],
)
def test_name_from_url(url: str, name: str) -> None:
    assert name_from_url(url) == name


async def test_new_entries_are_added_and_known_ones_left_alone(
    db: AsyncSession, http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    mock_greenhouse_board(respx_mock, "acmerobotics", "Acme Robotics")
    known = await upsert_company(db, "Globex Corp")
    known.watched = False
    known.watch_source = "user"
    await db.flush()

    added = await sync_preference_companies(
        db, http, settings, ["Acme Robotics", "Globex Corp", "globex corp"]
    )

    assert added == 1
    await db.refresh(known)
    assert known.watched is False
    acme = await upsert_company(db, "Acme Robotics")
    assert (acme.watched, acme.watch_source, acme.ats_slug) == (True, "user", "acmerobotics")


ACME_LISTED = ListedFirm("Acme Robotics", AtsProvider.GREENHOUSE, "acmerobotics")
GLOBEX_LISTED = ListedFirm("Globex Corp", AtsProvider.LEVER, "globex")


async def test_company_list_watches_its_verified_board_without_probing(
    db: AsyncSession, respx_mock: respx.MockRouter
) -> None:
    now = datetime.now(UTC)

    added = await sync_company_lists(db, [ACME_LISTED], keep=[], max_failures=5, now=now)

    assert added == 1
    acme = await upsert_company(db, "Acme Robotics")
    assert (acme.watched, acme.watch_source) == (True, LIST_SOURCE)
    assert (acme.ats_provider, acme.ats_slug, acme.ats_checked_at) == (
        AtsProvider.GREENHOUSE,
        "acmerobotics",
        now,
    )


async def test_company_list_watches_a_workday_board(db: AsyncSession) -> None:
    firm = ListedFirm("Initech", AtsProvider.WORKDAY, "initech|wd5|External")

    added = await sync_company_lists(db, [firm], keep=[], max_failures=5, now=datetime.now(UTC))

    assert added == 1
    initech = await upsert_company(db, "Initech")
    assert (initech.watched, initech.watch_source) == (True, LIST_SOURCE)
    assert (initech.ats_provider, initech.ats_slug) == (AtsProvider.WORKDAY, "initech|wd5|External")


async def test_company_list_rewatches_its_own_row_on_a_shared_board(db: AsyncSession) -> None:
    board = "initech|wd5|External"
    agency = await upsert_company(
        db, "Initrode Staffing", ats_provider=AtsProvider.WORKDAY, ats_slug=board
    )
    agency.watched, agency.watch_source = True, "adzuna"
    await db.flush()
    initech = await upsert_company(db, "Initech", ats_provider=AtsProvider.WORKDAY, ats_slug=board)
    initech.watched, initech.watch_source, initech.board_poll_failures = False, LIST_SOURCE, 0
    await db.flush()

    await sync_company_lists(
        db,
        [ListedFirm("Initech", AtsProvider.WORKDAY, board)],
        keep=[],
        max_failures=5,
        now=datetime.now(UTC),
    )

    assert (initech.watched, initech.watch_source) == (True, LIST_SOURCE)
    assert (agency.watched, agency.watch_source) == (True, "adzuna")


async def test_turning_company_lists_off_unwatches_only_list_firms(db: AsyncSession) -> None:
    now = datetime.now(UTC)
    mine = await upsert_company(db, "Initech")
    mine.watched, mine.watch_source = True, "user"
    await sync_company_lists(db, [ACME_LISTED], keep=[], max_failures=5, now=now)

    await sync_company_lists(db, [], keep=[], max_failures=5, now=now)

    acme = await upsert_company(db, "Acme Robotics")
    assert (acme.watched, acme.watch_source) == (False, LIST_SOURCE)
    assert (mine.watched, mine.watch_source) == (True, "user")
    # Turning it back on watches the firm again.
    await sync_company_lists(db, [ACME_LISTED], keep=[], max_failures=5, now=now)
    assert acme.watched is True


async def test_company_list_leaves_a_board_given_up_after_failures_unwatched(
    db: AsyncSession,
) -> None:
    now = datetime.now(UTC)
    await sync_company_lists(db, [ACME_LISTED], keep=[], max_failures=5, now=now)
    acme = await upsert_company(db, "Acme Robotics")
    acme.watched, acme.board_poll_failures = False, 5

    added = await sync_company_lists(db, [ACME_LISTED], keep=[], max_failures=5, now=now)

    assert added == 0
    assert (acme.watched, acme.watch_source) == (False, LIST_SOURCE)


async def test_removing_a_firm_from_a_list_unwatches_it(db: AsyncSession) -> None:
    now = datetime.now(UTC)
    await sync_company_lists(db, [ACME_LISTED, GLOBEX_LISTED], keep=[], max_failures=5, now=now)

    await sync_company_lists(db, [GLOBEX_LISTED], keep=[], max_failures=5, now=now)

    assert (await upsert_company(db, "Acme Robotics")).watched is False
    assert (await upsert_company(db, "Globex Corp")).watched is True


async def test_company_list_leaves_a_user_watched_company_alone(db: AsyncSession) -> None:
    mine = await upsert_company(db, "Acme Robotics")
    mine.watched, mine.watch_source = True, "user"
    other = await upsert_company(
        db, "Globex Corp", ats_provider=AtsProvider.ASHBY, ats_slug="globex-own"
    )
    other.watched, other.watch_source = True, "search"

    added = await sync_company_lists(
        db, [ACME_LISTED, GLOBEX_LISTED], keep=[], max_failures=5, now=datetime.now(UTC)
    )

    assert added == 0
    assert (mine.watch_source, mine.ats_slug) == ("user", None)
    assert (other.watch_source, other.ats_slug) == ("search", "globex-own")


async def test_a_preference_entry_takes_over_a_list_firm(
    db: AsyncSession, http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    now = datetime.now(UTC)
    await sync_company_lists(db, [ACME_LISTED], keep=[], max_failures=5, now=now)

    # No board mocked: the takeover keeps the list's verified board instead of probing.
    added = await sync_preference_companies(db, http, settings, ["Acme Robotics"])

    assert added == 1
    acme = await upsert_company(db, "Acme Robotics")
    assert (acme.watch_source, acme.ats_slug) == ("user", "acmerobotics")
    await sync_company_lists(db, [], keep=["Acme Robotics"], max_failures=5, now=now)
    assert (acme.watched, acme.watch_source) == (True, "user")


async def test_a_kept_preference_entry_stays_watched_when_its_list_is_off(
    db: AsyncSession,
) -> None:
    # As when the preference sync ran out of time before taking the list firm over.
    now = datetime.now(UTC)
    await sync_company_lists(db, [ACME_LISTED], keep=[], max_failures=5, now=now)

    await sync_company_lists(db, [], keep=["Acme Robotics"], max_failures=5, now=now)

    acme = await upsert_company(db, "Acme Robotics")
    assert (acme.watched, acme.watch_source) == (True, LIST_SOURCE)


async def test_httpie_is_a_name(
    db: AsyncSession, http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    mock_greenhouse_board(respx_mock, "somewhere", "Somewhere")

    await sync_preference_companies(db, http, settings, ["HTTPie"])

    company = await upsert_company(db, "HTTPie")
    assert (company.name, company.careers_url, company.watched) == ("HTTPie", None, True)


async def test_sync_watches_known_company_without_watch_source(
    db: AsyncSession, http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    mock_greenhouse_board(respx_mock, "acmerobotics", "Acme Robotics")
    # Met through an alert email, never put on the list.
    met = await upsert_company(db, "Acme Robotics")
    await db.flush()

    added = await sync_preference_companies(db, http, settings, ["Acme Robotics"])

    assert added == 1
    await db.refresh(met)
    assert (met.watched, met.watch_source, met.ats_slug) == (True, "user", "acmerobotics")


async def test_careers_url_overrides_stale_slug(
    db: AsyncSession, http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    company = await upsert_company(
        db, "Acme Robotics", ats_provider=AtsProvider.GREENHOUSE, ats_slug="oldslug"
    )
    await db.flush()
    mock_greenhouse_board(respx_mock, "acmerobotics", "Acme Robotics")

    await watch_company(
        db,
        http,
        settings,
        name="Acme Robotics",
        careers_url="https://boards.greenhouse.io/acmerobotics",
    )

    assert (company.ats_provider, company.ats_slug) == (AtsProvider.GREENHOUSE, "acmerobotics")


async def test_careers_url_on_a_board_that_does_not_exist_is_not_trusted(
    db: AsyncSession, http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    respx_mock.get(url__startswith="https://api.smartrecruiters.com/").respond(
        200, json={"totalFound": 0, "content": []}
    )
    respx_mock.route().respond(404)
    gone = "https://boards.greenhouse.io/zzyzx-gone"

    company = await watch_company(db, http, settings, name="Zzyzx Health", careers_url=gone)

    assert (company.ats_provider, company.ats_slug) == (None, None)
    assert (company.careers_url, company.watched) == (gone, True)


async def test_careers_page_overrides_stale_slug(
    db: AsyncSession, http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    company = await upsert_company(
        db, "Acme Robotics", ats_provider=AtsProvider.LEVER, ats_slug="oldslug"
    )
    await db.flush()
    respx_mock.get("https://acme.example/careers").respond(
        200, html='<a href="https://boards.greenhouse.io/acmerobotics">Open roles</a>'
    )
    mock_greenhouse_board(respx_mock, "acmerobotics", "Acme Robotics")

    await watch_company(
        db, http, settings, name="Acme Robotics", careers_url="https://acme.example/careers"
    )

    assert (company.ats_provider, company.ats_slug) == (AtsProvider.GREENHOUSE, "acmerobotics")


async def test_readding_failed_board_rediscovers(
    db: AsyncSession, http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    mock_greenhouse_board(respx_mock, "acmerobotics", "Acme Robotics")
    company = await upsert_company(
        db, "Acme Robotics", ats_provider=AtsProvider.GREENHOUSE, ats_slug="renamed-away"
    )
    company.watched = False
    company.watch_source = "discovered"
    company.board_poll_failures = 5
    company.board_poll_error = "HTTP 404"
    await db.flush()

    await watch_company(db, http, settings, name="Acme Robotics", careers_url=None)

    assert company.ats_slug == "acmerobotics"
    assert (company.watched, company.board_poll_failures, company.board_poll_error) == (
        True,
        0,
        None,
    )


async def test_readding_healthy_company_keeps_slug(
    db: AsyncSession, http: httpx.AsyncClient, settings: Settings
) -> None:
    # No board is mocked: a fresh search would fail to find this slug.
    company = await upsert_company(
        db, "Acme Robotics", ats_provider=AtsProvider.LEVER, ats_slug="acme-robotics"
    )
    await db.flush()

    await watch_company(db, http, settings, name="Acme Robotics", careers_url=None)

    assert (company.ats_provider, company.ats_slug) == (AtsProvider.LEVER, "acme-robotics")
    assert (company.watched, company.watch_source) == (True, "user")


async def test_readding_after_a_hiccup_keeps_slug_when_nothing_better_is_found(
    db: AsyncSession, http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    # One flaky poll, and a fresh search finds nothing: the board on file is still the best guess.
    respx_mock.route().respond(404)
    company = await upsert_company(
        db, "Acme Robotics", ats_provider=AtsProvider.GREENHOUSE, ats_slug="acmeinc"
    )
    company.watch_source = "discovered"
    company.board_poll_failures = 1
    company.board_poll_error = "HTTP 503"
    await db.flush()

    await watch_company(db, http, settings, name="Acme Robotics", careers_url=None)

    assert (company.ats_provider, company.ats_slug) == (AtsProvider.GREENHOUSE, "acmeinc")


async def test_searched_boards_are_watched_and_decided_companies_left_alone(
    db: AsyncSession,
) -> None:
    unwatched = await upsert_company(db, "Globex Corp")
    unwatched.watched = False
    unwatched.watch_source = "user"
    has_board = await upsert_company(
        db, "Initech", ats_provider=AtsProvider.LEVER, ats_slug="initech-old"
    )
    same_board = await upsert_company(
        db, "Hooli Inc", ats_provider=AtsProvider.ASHBY, ats_slug="hooli"
    )
    alert_only = await upsert_company(db, "Vandelay Industries")
    await db.flush()

    added = await watch_searched_boards(
        db,
        [
            Board(AtsProvider.GREENHOUSE, "acmerobotics", "Acme Robotics"),
            Board(AtsProvider.WORKDAY, "umbrella-corp|wd5|External"),
            Board(AtsProvider.GREENHOUSE, "globex", "Globex Corp"),
            Board(AtsProvider.GREENHOUSE, "initech", "Initech"),
            Board(AtsProvider.ASHBY, "Hooli", "Someone Else"),
            Board(AtsProvider.LEVER, "vandelay", "Vandelay Industries"),
        ],
    )

    assert added == 3
    acme = await upsert_company(db, "Acme Robotics")
    assert (acme.watched, acme.watch_source, acme.ats_provider, acme.ats_slug) == (
        True, "search", AtsProvider.GREENHOUSE, "acmerobotics",
    )  # fmt: skip
    umbrella = await upsert_company(db, "Umbrella Corp")
    assert (umbrella.watch_source, umbrella.ats_slug) == ("search", "umbrella-corp|wd5|External")
    assert (unwatched.watched, unwatched.watch_source, unwatched.ats_slug) == (False, "user", None)
    assert (has_board.ats_slug, has_board.watch_source) == ("initech-old", None)
    assert (same_board.name, same_board.watch_source) == ("Hooli Inc", None)
    assert (alert_only.watched, alert_only.watch_source, alert_only.ats_slug) == (
        True, "search", "vandelay",
    )  # fmt: skip


async def test_searched_boards_stop_at_the_weekly_cap(db: AsyncSession) -> None:
    added = await watch_searched_boards(
        db,
        [
            Board(AtsProvider.GREENHOUSE, "acmerobotics", "Acme Robotics"),
            Board(AtsProvider.LEVER, "initech", "Initech"),
            Board(AtsProvider.ASHBY, "hooli", "Hooli Inc"),
        ],
        max_new=2,
    )

    assert added == 2
    assert (await upsert_company(db, "Acme Robotics")).watch_source == "search"
    assert (await upsert_company(db, "Initech")).watch_source == "search"
    assert (await upsert_company(db, "Hooli Inc")).watch_source is None


async def test_a_nameless_icims_board_is_named_without_its_prefix(db: AsyncSession) -> None:
    added = await watch_searched_boards(
        db,
        [
            Board(AtsProvider.ICIMS, "careers-commonspirit"),
            Board(AtsProvider.ICIMS, "jobs-childrensmercykc"),
        ],
    )

    assert added == 2
    assert (await upsert_company(db, "Commonspirit")).ats_slug == "careers-commonspirit"
    assert (await upsert_company(db, "Childrensmercykc")).ats_slug == "jobs-childrensmercykc"


async def test_a_nameless_taleo_board_is_named_after_its_tenant(db: AsyncSession) -> None:
    added = await watch_searched_boards(db, [Board(AtsProvider.TALEO, "textron|textron")])

    assert added == 1
    company = await upsert_company(db, "Textron")
    assert (company.ats_provider, company.ats_slug) == (AtsProvider.TALEO, "textron|textron")
    assert company.watch_source == "search"


async def test_an_oracle_board_is_only_watched_under_the_name_its_site_gives(
    db: AsyncSession,
) -> None:
    # An Oracle host is a pod code, which names nobody.
    nameless = "ejis.fa.us6.oraclecloud.com|CX"
    named = "abcd.fa.us2.oraclecloud.com|CX_1"
    added = await watch_searched_boards(
        db,
        [Board(AtsProvider.ORACLE, nameless), Board(AtsProvider.ORACLE, named, "Acme Robotics")],
    )

    assert added == 1
    company = await upsert_company(db, "Acme Robotics")
    assert (company.ats_provider, company.ats_slug) == (AtsProvider.ORACLE, named)
    assert company.watch_source == "search"
    assert (await upsert_company(db, "Ejis.Fa.Us6.Oraclecloud.Com")).ats_slug is None


async def test_taleo_careers_url_is_only_a_board_when_its_section_lists_jobs(
    db: AsyncSession, http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    section = "https://acme.taleo.net/careersection/external/jobsearch.ftl"
    respx_mock.get("https://acme.taleo.net/robots.txt").respond(404)
    page = respx_mock.get(section)
    # Some sections send their search to a sign-in or the employer's own site.
    page.respond(302, headers={"location": "/careersection/external/mysubmissions.ftl?lang=en"})
    respx_mock.get(url__startswith="https://api.smartrecruiters.com/").respond(
        200, json={"totalFound": 0, "content": []}
    )
    respx_mock.route().respond(404)

    company = await watch_company(db, http, settings, name="Zzyzx Health", careers_url=section)
    assert company.ats_slug is None
    assert company.careers_url == section
    assert company.watched

    page.respond(200, html="<script>var require = {portalNo: '101'};</script>")
    company = await watch_company(db, http, settings, name="Zzyzx Health", careers_url=section)
    assert (company.ats_provider, company.ats_slug) == (AtsProvider.TALEO, "acme|external")


ORACLE_HOST = "https://abcd.fa.us2.oraclecloud.com"
ORACLE_URL = f"{ORACLE_HOST}/hcmUI/CandidateExperience/en/sites/CX_1"
ORACLE_SLUG = "abcd.fa.us2.oraclecloud.com|CX_1"


def mock_oracle_site(respx_mock: respx.MockRouter, name: str) -> respx.Route:
    respx_mock.get(f"{ORACLE_HOST}/robots.txt").respond(404)
    return respx_mock.get(ORACLE_URL).respond(
        200,
        html=f'<meta property="og:site_name" content="{name}"/><div data-sitenumber="CX_1">',
    )


async def test_an_oracle_careers_url_is_watched_under_the_name_its_site_gives(
    db: AsyncSession, http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    # The host is a pod code, so the address names nobody.
    mock_oracle_site(respx_mock, "Acme Robotics")

    company = await watch_company(db, http, settings, name=None, careers_url=ORACLE_URL)

    assert company.name == "Acme Robotics"
    assert (company.ats_provider, company.ats_slug) == (AtsProvider.ORACLE, ORACLE_SLUG)

    typed = await watch_company(db, http, settings, name="Acme Corp", careers_url=ORACLE_URL)
    assert typed.name == "Acme Corp"


async def test_an_oracle_careers_url_with_the_sites_name_is_watched_under_its_number(
    db: AsyncSession, http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    mock_oracle_site(respx_mock, "Acme Robotics")
    by_name = f"{ORACLE_HOST}/hcmUI/CandidateExperience/en/sites/careers"
    respx_mock.get(by_name).respond(
        200,
        html='<meta property="og:site_name" content="Acme Robotics"/>'
        f'<base href="/" data-apibaseurl="{ORACLE_HOST}:443" data-sitenumber="CX_1">',
    )

    company = await watch_company(db, http, settings, name=None, careers_url=by_name)

    assert company.name == "Acme Robotics"
    assert (company.ats_provider, company.ats_slug) == (AtsProvider.ORACLE, ORACLE_SLUG)

    # The same board under its number is the same company.
    again = await watch_company(db, http, settings, name=None, careers_url=ORACLE_URL)
    assert again.id == company.id
    other = await watch_company(db, http, settings, name=None, careers_url=by_name)
    assert other.id == company.id
    assert await _on_oracle_board(db) == ["Acme Robotics"]


async def test_sync_leaves_a_careers_url_alone_once_its_company_was_decided_on(
    db: AsyncSession, http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    site = mock_oracle_site(respx_mock, "Acme Robotics")
    assert await sync_preference_companies(db, http, settings, [ORACLE_URL]) == 1
    company = await upsert_company(db, "Acme Robotics")
    assert company.ats_slug == ORACLE_SLUG
    company.watched = False
    await db.flush()
    asked = len(site.calls)

    assert await sync_preference_companies(db, http, settings, [ORACLE_URL]) == 0
    assert (company.watched, len(site.calls)) == (False, asked)


async def test_an_oracle_site_that_names_nobody_keeps_the_name_from_its_address(
    db: AsyncSession, http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    mock_oracle_site(respx_mock, "Candidate Experience site")

    company = await watch_company(db, http, settings, name=None, careers_url=ORACLE_URL)

    assert company.name == name_from_url(ORACLE_URL)
    assert company.ats_slug == ORACLE_SLUG


async def test_a_board_whose_address_names_the_company_keeps_that_name(
    db: AsyncSession, http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    mock_greenhouse_board(respx_mock, "acmerobotics", "Acme Robotics Holdings")

    company = await watch_company(
        db, http, settings, name=None, careers_url="https://boards.greenhouse.io/acmerobotics"
    )

    assert (company.name, company.ats_slug) == ("Acmerobotics", "acmerobotics")


async def _on_oracle_board(db: AsyncSession) -> list[str]:
    rows = await db.scalars(select(Company.name).where(Company.ats_slug == ORACLE_SLUG))
    return sorted(rows)


async def test_a_company_named_after_its_oracle_host_is_renamed_once_the_site_names_it(
    db: AsyncSession, http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    mock_oracle_site(respx_mock, "Candidate Experience site")
    first = await watch_company(db, http, settings, name=None, careers_url=ORACLE_URL)
    assert first.name == name_from_url(ORACLE_URL)

    mock_oracle_site(respx_mock, "Acme Robotics")
    again = await watch_company(db, http, settings, name=None, careers_url=ORACLE_URL)

    assert again.id == first.id
    assert await _on_oracle_board(db) == ["Acme Robotics"]
    assert await upsert_company(db, "acme robotics") is again


async def test_a_nameless_readd_reuses_the_company_already_on_the_board(
    db: AsyncSession, http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    mock_oracle_site(respx_mock, "Acme Robotics")
    typed = await watch_company(db, http, settings, name="Acme Corp", careers_url=ORACLE_URL)
    typed.watched = False

    again = await watch_company(db, http, settings, name=None, careers_url=ORACLE_URL)

    assert (again.id, again.watched) == (typed.id, True)
    assert await _on_oracle_board(db) == ["Acme Corp"]


async def test_a_host_named_company_keeps_its_name_when_the_sites_name_is_taken(
    db: AsyncSession, http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    mock_oracle_site(respx_mock, "Candidate Experience site")
    first = await watch_company(db, http, settings, name=None, careers_url=ORACLE_URL)
    other = await upsert_company(db, "Acme Robotics")

    mock_oracle_site(respx_mock, "Acme Robotics")
    again = await watch_company(db, http, settings, name=None, careers_url=ORACLE_URL)

    assert again.id == first.id
    assert again.name == name_from_url(ORACLE_URL)
    assert other.ats_slug is None


async def test_a_nameless_readd_reuses_the_company_holding_the_careers_url(
    db: AsyncSession, http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    # The site is down, so there's no board to match on, only the address.
    held = await upsert_company(db, "Acme Robotics", careers_url=ORACLE_URL)
    respx_mock.get(f"{ORACLE_HOST}/robots.txt").respond(404)
    respx_mock.get(ORACLE_URL).respond(500)
    respx_mock.route().respond(404)

    again = await watch_company(db, http, settings, name=None, careers_url=ORACLE_URL)

    assert again.id == held.id
    assert await db.scalar(select(func.count()).select_from(Company)) == 1


async def test_the_company_on_the_board_is_reused_ahead_of_one_that_only_shares_the_address(
    db: AsyncSession, http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    mock_oracle_site(respx_mock, "Acme Robotics")
    stale = await upsert_company(db, "Old Co", careers_url=ORACLE_URL)
    stale.created_at = datetime(2020, 1, 1, tzinfo=UTC)
    on_board = await upsert_company(
        db, "Acme Corp", ats_provider=AtsProvider.ORACLE, ats_slug=ORACLE_SLUG
    )
    await db.flush()

    again = await watch_company(db, http, settings, name=None, careers_url=ORACLE_URL)

    assert again.id == on_board.id
    assert stale.ats_slug is None


async def test_a_nameless_readd_off_oracle_reuses_the_company_and_keeps_its_name(
    db: AsyncSession, http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    mock_greenhouse_board(respx_mock, "acmerobotics", "Acme Robotics Holdings")
    held = await upsert_company(
        db, "Acme Robotics Holdings", ats_provider=AtsProvider.GREENHOUSE, ats_slug="acmerobotics"
    )

    again = await watch_company(
        db, http, settings, name=None, careers_url="https://boards.greenhouse.io/acmerobotics"
    )

    assert (again.id, again.name) == (held.id, "Acme Robotics Holdings")
    assert await db.scalar(select(func.count()).select_from(Company)) == 1


async def test_sync_leaves_a_board_address_alone_once_the_company_on_it_was_decided_on(
    db: AsyncSession, http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    mock_greenhouse_board(respx_mock, "acmerobotics", "Acme Robotics Holdings")
    # Found by discovery under its own name, with no careers page on file, then unwatched.
    decided = await upsert_company(
        db, "Acme Robotics Holdings", ats_provider=AtsProvider.GREENHOUSE, ats_slug="acmerobotics"
    )
    decided.watch_source = "discovered"
    await db.flush()

    entry = "https://boards.greenhouse.io/acmerobotics"
    assert await sync_preference_companies(db, http, settings, [entry]) == 0
    assert (decided.watched, decided.watch_source) == (False, "discovered")


async def test_sync_leaves_a_decided_board_alone_when_an_undecided_company_has_the_addresss_name(
    db: AsyncSession, http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    mock_greenhouse_board(respx_mock, "acmerobotics", "Acme Robotics Holdings")
    decided = await upsert_company(
        db, "Acme Robotics Holdings", ats_provider=AtsProvider.GREENHOUSE, ats_slug="acmerobotics"
    )
    decided.watch_source = "discovered"
    entry = "https://boards.greenhouse.io/acmerobotics"
    # Only met through an alert email, under the name the address would give.
    met = await upsert_company(db, name_from_url(entry))
    await db.flush()

    assert await sync_preference_companies(db, http, settings, [entry]) == 0
    assert (decided.watched, met.watched) == (False, False)


async def test_with_no_board_found_a_boardless_company_is_not_put_first(
    db: AsyncSession, http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    held = await upsert_company(
        db,
        "Acme Corp",
        careers_url=ORACLE_URL,
        ats_provider=AtsProvider.ORACLE,
        ats_slug=ORACLE_SLUG,
    )
    held.created_at = datetime(2020, 1, 1, tzinfo=UTC)
    newer = await upsert_company(db, "Old Co", careers_url=ORACLE_URL)
    await db.flush()
    respx_mock.get(f"{ORACLE_HOST}/robots.txt").respond(404)
    respx_mock.get(ORACLE_URL).respond(500)
    respx_mock.route().respond(404)

    again = await watch_company(db, http, settings, name=None, careers_url=ORACLE_URL)

    assert again.id == held.id
    assert newer.watched is False


async def test_a_company_with_the_same_slug_on_another_ats_is_not_the_one_on_the_board(
    db: AsyncSession, http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    mock_oracle_site(respx_mock, "Acme Robotics")
    other = await upsert_company(
        db,
        "Old Co",
        careers_url=ORACLE_URL,
        ats_provider=AtsProvider.GREENHOUSE,
        ats_slug=ORACLE_SLUG,
    )
    other.created_at = datetime(2020, 1, 1, tzinfo=UTC)
    on_board = await upsert_company(
        db, "Acme Corp", ats_provider=AtsProvider.ORACLE, ats_slug=ORACLE_SLUG
    )
    await db.flush()

    again = await watch_company(db, http, settings, name=None, careers_url=ORACLE_URL)

    assert again.id == on_board.id
    assert other.ats_provider is AtsProvider.GREENHOUSE


async def test_a_board_is_matched_whatever_the_case_of_the_slug_on_file(
    db: AsyncSession, http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    mock_greenhouse_board(respx_mock, "acmerobotics", "Acme Robotics Holdings")
    held = await upsert_company(
        db, "Acme Robotics Holdings", ats_provider=AtsProvider.GREENHOUSE, ats_slug="AcmeRobotics"
    )
    held.watch_source = "search"
    await db.flush()
    entry = "https://boards.greenhouse.io/acmerobotics"

    assert await sync_preference_companies(db, http, settings, [entry]) == 0
    again = await watch_company(db, http, settings, name=None, careers_url=entry)

    assert again.id == held.id
    assert await db.scalar(select(func.count()).select_from(Company)) == 1


async def test_the_company_on_the_board_comes_first_whatever_the_case_of_its_slug(
    db: AsyncSession, http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    mock_greenhouse_board(respx_mock, "acmerobotics", "Acme Robotics Holdings")
    entry = "https://boards.greenhouse.io/acmerobotics"
    stale = await upsert_company(db, "Old Co", careers_url=entry)
    stale.created_at = datetime(2020, 1, 1, tzinfo=UTC)
    on_board = await upsert_company(
        db, "Acme Robotics Holdings", ats_provider=AtsProvider.GREENHOUSE, ats_slug="AcmeRobotics"
    )
    await db.flush()

    again = await watch_company(db, http, settings, name=None, careers_url=entry)

    assert again.id == on_board.id
    assert stale.watched is False


async def test_sync_watches_an_undecided_company_named_after_the_address(
    db: AsyncSession, http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    mock_greenhouse_board(respx_mock, "acmerobotics", "Acme Robotics Holdings")
    entry = "https://boards.greenhouse.io/acmerobotics"
    met = await upsert_company(db, name_from_url(entry))

    assert await sync_preference_companies(db, http, settings, [entry]) == 1
    assert (met.watched, met.ats_slug) == (True, "acmerobotics")


OTHER_ORACLE_URL = "https://wxyz.fa.us6.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX"
OTHER_ORACLE_SLUG = "wxyz.fa.us6.oraclecloud.com|CX"


def mock_other_oracle_site(respx_mock: respx.MockRouter, name: str) -> None:
    respx_mock.get("https://wxyz.fa.us6.oraclecloud.com/robots.txt").respond(404)
    respx_mock.get(OTHER_ORACLE_URL).respond(
        200, html=f'<meta property="og:site_name" content="{name}"/><div data-sitenumber="CX">'
    )


async def test_two_oracle_sites_with_the_same_name_stay_two_companies(
    db: AsyncSession, http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    mock_oracle_site(respx_mock, "Join Us")
    mock_other_oracle_site(respx_mock, "Join Us")
    first = await watch_company(db, http, settings, name=None, careers_url=ORACLE_URL)

    second = await watch_company(db, http, settings, name=None, careers_url=OTHER_ORACLE_URL)

    assert second.id != first.id
    assert (first.name, first.ats_slug, first.careers_url) == ("Join Us", ORACLE_SLUG, ORACLE_URL)
    assert second.name == "Join Us (wxyz.fa.us6.oraclecloud.com CX)"
    assert (second.ats_slug, second.careers_url) == (OTHER_ORACLE_SLUG, OTHER_ORACLE_URL)
    assert second.watched

    again = await watch_company(db, http, settings, name=None, careers_url=OTHER_ORACLE_URL)
    assert again.id == second.id
    assert await db.scalar(select(func.count()).select_from(Company)) == 2


async def test_sync_keeps_two_oracle_sites_with_the_same_name_apart(
    db: AsyncSession, http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    mock_oracle_site(respx_mock, "Join Us")
    mock_other_oracle_site(respx_mock, "Join Us")
    entries = [ORACLE_URL, OTHER_ORACLE_URL]

    assert await sync_preference_companies(db, http, settings, entries) == 2
    assert await sync_preference_companies(db, http, settings, entries) == 0

    slugs = await db.scalars(select(Company.ats_slug).order_by(Company.ats_slug))
    assert list(slugs) == [ORACLE_SLUG, OTHER_ORACLE_SLUG]


async def test_a_site_takes_over_a_company_of_its_name_whose_board_keeps_failing(
    db: AsyncSession, http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    # A company that moved its site is still the same company.
    mock_other_oracle_site(respx_mock, "Acme Robotics")
    moved = await upsert_company(
        db, "Acme Robotics", ats_provider=AtsProvider.ORACLE, ats_slug=ORACLE_SLUG
    )
    moved.board_poll_failures = 3
    await db.flush()

    company = await watch_company(db, http, settings, name=None, careers_url=OTHER_ORACLE_URL)

    assert (company.id, company.name) == (moved.id, "Acme Robotics")
    assert company.ats_slug == OTHER_ORACLE_SLUG


async def test_a_site_takes_over_a_company_of_its_name_that_has_no_board(
    db: AsyncSession, http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    mock_oracle_site(respx_mock, "Acme Robotics")
    met = await upsert_company(db, "Acme Robotics")

    company = await watch_company(db, http, settings, name=None, careers_url=ORACLE_URL)

    assert (company.id, company.ats_slug) == (met.id, ORACLE_SLUG)


async def test_a_site_takes_over_a_company_of_its_name_on_another_ats(
    db: AsyncSession, http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    mock_oracle_site(respx_mock, "Acme Robotics")
    moved = await upsert_company(
        db, "Acme Robotics", ats_provider=AtsProvider.GREENHOUSE, ats_slug="acmerobotics"
    )

    company = await watch_company(db, http, settings, name=None, careers_url=ORACLE_URL)

    assert (company.id, company.name) == (moved.id, "Acme Robotics")
    assert (company.ats_provider, company.ats_slug) == (AtsProvider.ORACLE, ORACLE_SLUG)


@pytest.mark.parametrize(
    "week",
    [
        # A Monday, the Sunday a late run can still fall on, and the Monday after.
        (datetime(2026, 11, 9, 6, 13, tzinfo=UTC), 105704),
        (datetime(2026, 11, 15, 23, 59, tzinfo=UTC), 105704),
        (datetime(2026, 11, 16, 0, 0, tzinfo=UTC), 105705),
    ],
)
async def test_board_search_takes_a_new_turn_each_week(
    committed: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    week: tuple[datetime, int],
) -> None:
    now, turn = week
    asked: dict[str, Any] = {}

    class Clock:
        @staticmethod
        def now(tz: object) -> datetime:
            return now

    async def find(*args: object, **kwargs: object) -> list[Board]:
        asked.update(kwargs)
        return []

    monkeypatch.setattr(watchlist, "datetime", Clock)
    monkeypatch.setattr(watchlist, "find_boards", find)

    prefs = Preferences(titles=["Analyst"])
    assert await search_for_boards(committed, http, settings, prefs, budget=None, deadline=0.0) == {
        "found": 0,
        "added": 0,
    }
    assert asked["turn"] == turn
    assert asked["limit"] == settings.board_search_queries_per_week
