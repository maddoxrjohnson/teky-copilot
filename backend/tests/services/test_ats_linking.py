import httpx
import pytest
import respx
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from teky.config import Settings
from teky.db.models import Company, Job
from teky.domain.enums import AtsProvider
from teky.services.ats_linking import AtsLinker
from tests.ats.conftest import fixture, taleo_page

pytestmark = pytest.mark.db

THR_HOST = "https://texashealth.taleo.net"


async def test_a_taleo_board_is_read_through_one_site_per_run(
    committed: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    settings: Settings,
    respx_mock: respx.MockRouter,
) -> None:
    robots = respx_mock.get(f"{THR_HOST}/robots.txt").respond(404)
    section = respx_mock.get(f"{THR_HOST}/careersection/ex3/jobsearch.ftl")
    section.respond(200, html=taleo_page("thr-jobsearch.html"))
    respx_mock.post(f"{THR_HOST}/careersection/rest/jobboard/searchjobs").respond(
        200, json=fixture("taleo/thr-search-all.json")
    )
    detail = respx_mock.get(f"{THR_HOST}/careersection/ex3/jobdetail.ftl")
    detail.respond(200, html=taleo_page("thr-detail.html"))
    respx_mock.get("https://jobs.texashealth.example/robots.txt").respond(404)
    respx_mock.get("https://jobs.texashealth.example/").respond(
        200, html=f'<a href="{THR_HOST}/careersection/ex3/jobsearch.ftl">Search jobs</a>'
    )
    company = Company(
        name="Texas Health Resources", careers_url="https://jobs.texashealth.example/"
    )
    job = Job(
        company=company,
        title="Talent Management Systems Support Specialist - LMS",
        location="Arlington, TX",
        apply_url="https://mail.example/alert/1",
        sources=[],
    )

    lookup = await AtsLinker(committed, http=http, settings=settings).lookup(job)

    assert lookup.found == (AtsProvider.TALEO, "texashealth|ex3")
    assert lookup.match is not None
    assert lookup.match.description_text
    assert detail.call_count == 1
    # Discovery's probe, the title search and the description share one site.
    assert robots.call_count == 1
    assert section.call_count == 1
