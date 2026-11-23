from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
import respx

from teky.config import Settings
from teky.domain.enums import JobSource
from teky.domain.jobs import aggregator_link
from teky.http import create_http_client
from teky.ingest.feeds import FEEDS
from teky.ingest.feeds.zapply import INTERNSHIPS, NEW_GRAD
from teky.preferences import Preferences

FIXTURES = Path(__file__).parents[2] / "fixtures/feeds/zapply"
NOW = datetime(2026, 11, 19, 12, tzinfo=UTC)
PREFS = Preferences(titles=["Software Engineer"])


def readme(name: str) -> str:
    return (FIXTURES / f"{name}.md").read_text()


async def no_sleep(seconds: float) -> None:
    pass


@pytest.fixture
async def http(settings: Settings) -> AsyncIterator[httpx.AsyncClient]:
    async with create_http_client(settings, sleep=no_sleep) as client:
        yield client


def everything(settings: Settings) -> Settings:
    return settings.model_copy(update={"feed_first_run_days": 365})


def test_both_feeds_are_registered() -> None:
    assert FEEDS["zapply_new_grad"] is NEW_GRAD
    assert FEEDS["zapply_internships"] is INTERNSHIPS
    assert not NEW_GRAD.internships
    assert INTERNSHIPS.internships


async def test_zapply_new_grad_parses_fixture(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    respx_mock.get(NEW_GRAD.url).respond(200, text=readme("new_grad"), headers={"ETag": '"abc"'})

    fetched = await NEW_GRAD.fetch(http, everything(settings), PREFS, cursor={}, now=NOW)

    by_id = {p.external_id: p for p in fetched.postings}
    # Every table is read, the Security one too, though its heading has a padlock.
    assert len(by_id) == 28
    boeing = by_id["zapply_new_grad:workday-boeing-external-careers-JR2026530221"]
    link = "https://zapply.jobs/l/d/workday-boeing-external-careers-JR2026530221?s=gh-new-grad-jobs-2027"
    assert boeing.company_name == "Boeing"
    assert boeing.title == "Software Engineer (Associate or Experienced)"
    assert boeing.location == "Colorado Springs, CO"
    assert boeing.posted_at == NOW - timedelta(minutes=11)
    assert boeing.source is JobSource.AGGREGATOR
    # A Workday link can't be rebuilt from the redirect, so it stays an aggregator link.
    assert boeing.apply_url == link
    assert aggregator_link(boeing.apply_url)
    assert boeing.raw == {"via": "feed", "feed": "zapply_new_grad", "link": link}
    wellmark = by_id["zapply_new_grad:sr-WellmarkInc-744000148918178"]
    assert wellmark.posted_at == datetime(2026, 9, 11, tzinfo=UTC)
    assert by_id["zapply_new_grad:workday-selinc-sel-2026-24060"].posted_at is None
    assert fetched.cursor == {"etag": '"abc"', "seen_through": int(NOW.timestamp())}


async def test_zapply_links_naming_an_ats_job_are_rebuilt(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    respx_mock.get(NEW_GRAD.url).respond(200, text=readme("new_grad"))

    fetched = await NEW_GRAD.fetch(http, everything(settings), PREFS, cursor={}, now=NOW)

    by_company = {p.company_name: p for p in fetched.postings}
    assert (
        by_company["Truveta"].apply_url
        == "https://job-boards.greenhouse.io/truveta/jobs/6249810004"
    )
    assert by_company["Truveta"].raw["link"].startswith("https://zapply.jobs/l/d/greenhouse-")
    assert by_company["OpenAI"].apply_url == (
        "https://jobs.ashbyhq.com/openai/2893060b-3795-4780-b538-48bb7d52254b"
    )
    assert by_company["Zoox"].apply_url == (
        "https://jobs.lever.co/zoox/6a2a0d85-f466-4177-8236-eac6e2df2e93"
    )
    assert by_company["Zoox"].title == "UX Designer Intern [Summer 2027]"
    assert aggregator_link(by_company["Mytra"].apply_url)


async def test_zapply_smartrecruiters_link_is_rebuilt(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    respx_mock.get(NEW_GRAD.url).respond(200, text=readme("new_grad"))

    fetched = await NEW_GRAD.fetch(http, everything(settings), PREFS, cursor={}, now=NOW)

    by_id = {p.external_id: p for p in fetched.postings}
    wellmark = by_id["zapply_new_grad:sr-WellmarkInc-744000148918178"]
    assert wellmark.apply_url == "https://jobs.smartrecruiters.com/WellmarkInc/744000148918178"
    assert not aggregator_link(wellmark.apply_url)


async def test_zapply_lever_and_ashby_slugs_with_hyphens_are_rebuilt(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    lever_id = "0f42ac76-3821-4805-8b59-446477d1e1db"
    ashby_id = "2893060b-3795-4780-b538-48bb7d52254b"
    base = "https://zapply.jobs/l/d/"
    text = "\n".join(
        [
            "| Company | Apply | Role | Location | Posted |",
            "|---|---|---|---|---|",
            f"| Acme Labs | [Apply]({base}lever-acme-labs-{lever_id}) | Engineer | Remote | 1d |",
            f"| Foo Bar | [Apply]({base}ashby-Foo.Bar-{ashby_id}) | Engineer | Remote | 1d |",
            f"| Nope | [Apply]({base}lever-acme-notauuid) | Engineer | Remote | 1d |",
        ]
    )
    respx_mock.get(NEW_GRAD.url).respond(200, text=text)

    fetched = await NEW_GRAD.fetch(http, everything(settings), PREFS, cursor={}, now=NOW)

    by_company = {p.company_name: p for p in fetched.postings}
    assert by_company["Acme Labs"].apply_url == f"https://jobs.lever.co/acme-labs/{lever_id}"
    assert by_company["Foo Bar"].apply_url == f"https://jobs.ashbyhq.com/Foo.Bar/{ashby_id}"
    assert by_company["Nope"].apply_url == f"{base}lever-acme-notauuid"


async def test_zapply_internships_parses_fixture(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    respx_mock.get(INTERNSHIPS.url).respond(200, text=readme("internships"))

    fetched = await INTERNSHIPS.fetch(http, everything(settings), PREFS, cursor={}, now=NOW)

    assert len(fetched.postings) == 22
    assert all(p.raw["internship"] is True for p in fetched.postings)
    assert all(p.external_id.startswith("zapply_internships:") for p in fetched.postings)


async def test_zapply_reads_back_the_first_run_days_from_its_cursor(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    respx_mock.get(NEW_GRAD.url).respond(200, text=readme("new_grad"))
    yesterday = int((NOW - timedelta(days=1)).timestamp())

    fetched = await NEW_GRAD.fetch(
        http, settings, PREFS, cursor={"seen_through": yesterday}, now=NOW
    )

    ids = {p.external_id.split(":", 1)[1] for p in fetched.postings}
    assert "workday-boeing-external-careers-JR2026530221" in ids
    # Ages count from the job's own post date, so a job a week old can be new to the list.
    assert "workday-bloomenergy-bloomenergycareers-JR-25362" in ids
    assert "sr-WellmarkInc-744000148918178" not in ids
    # Undated jobs are left to the id check.
    assert "workday-selinc-sel-2026-24060" in ids


async def test_zapply_a_long_paused_list_does_not_flood_old_jobs(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    link = "[Apply](https://zapply.jobs/l/d/greenhouse-acme-{}?s=x)"
    text = "\n".join(
        [
            "| Company | Role | Location | Posted | Apply |",
            "|---|---|---|---|---|",
            f"| Acme | Engineer | Remote | 1w | {link.format(1)} |",
            f"| Acme | Analyst | Remote | 1mo | {link.format(2)} |",
        ]
    )
    respx_mock.get(NEW_GRAD.url).respond(200, text=text)
    weeks_ago = int((NOW - timedelta(weeks=5)).timestamp())

    fetched = await NEW_GRAD.fetch(
        http, settings, PREFS, cursor={"seen_through": weeks_ago}, now=NOW
    )

    assert [p.external_id for p in fetched.postings] == ["zapply_new_grad:greenhouse-acme-1"]


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("zapply.jobs/l/d/", "zapply.jobs/jobs/"),
        ("| **Apply** |", "| Link |"),
    ],
)
async def test_zapply_a_list_that_no_longer_parses_fails_the_read(
    http: httpx.AsyncClient,
    respx_mock: respx.MockRouter,
    settings: Settings,
    old: str,
    new: str,
) -> None:
    text = readme("new_grad")
    assert old in text
    respx_mock.get(NEW_GRAD.url).respond(200, text=text.replace(old, new))

    with pytest.raises(ValueError, match="zapply_new_grad"):
        await NEW_GRAD.fetch(http, settings, PREFS, cursor={}, now=NOW)


async def test_zapply_a_list_of_only_closed_or_old_jobs_is_not_an_error(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    link = "[Apply](https://zapply.jobs/l/d/greenhouse-acme-{}?s=x)"
    text = "\n".join(
        [
            "| Company | Role | Location | Posted | Apply |",
            "|---|---|---|---|---|",
            f"| Acme | Engineer | Remote | 1d | 🔒 {link.format(1)} |",
            f"| Acme | Analyst | Remote | 3mo | {link.format(2)} |",
        ]
    )
    respx_mock.get(NEW_GRAD.url).respond(200, text=text)

    fetched = await NEW_GRAD.fetch(http, settings, PREFS, cursor={}, now=NOW)

    assert fetched.postings == []


async def test_zapply_an_empty_last_cell_keeps_its_row(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter, settings: Settings
) -> None:
    text = "\n".join(
        [
            "| Company | Apply | Role | Location | Posted |",
            "|---|---|---|---|---|",
            "| Acme | [Apply](https://zapply.jobs/l/d/greenhouse-acme-1) | Engineer | Remote ||",
        ]
    )
    respx_mock.get(NEW_GRAD.url).respond(200, text=text)

    fetched = await NEW_GRAD.fetch(http, settings, PREFS, cursor={}, now=NOW)

    assert [p.title for p in fetched.postings] == ["Engineer"]
    assert fetched.postings[0].posted_at is None
