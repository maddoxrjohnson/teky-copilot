import dataclasses
import json
import re
from collections.abc import Callable
from datetime import UTC, datetime

import httpx
import pytest
import respx

from teky.ats import (
    AtsJob,
    Board,
    fetch_jobs,
    greenhouse,
    html_to_text,
    icims,
    lever,
    oracle,
    smartrecruiters,
    successfactors,
    taleo,
    with_description,
    workday,
)
from teky.ats.base import BoardNotFound
from teky.ats.clients import CLIENTS, SEARCHED, Visits, fetch_board
from teky.ats.resolver import resolve
from teky.domain.enums import AtsProvider, Workplace
from teky.http import BlockedHostError, RefusedHost
from tests.ats.conftest import fixture, icims_page, oracle_page, sf_page, taleo_page
from tests.factories import posting

NOW = datetime(2026, 10, 20, 12, tzinfo=UTC)


async def test_greenhouse_jobs_are_normalized(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    route = respx_mock.get("https://boards-api.greenhouse.io/v1/boards/acmerobotics/jobs").respond(
        200, json=fixture("greenhouse_jobs.json")
    )
    new_grad, senior = await fetch_jobs(http, AtsProvider.GREENHOUSE, "acmerobotics")

    assert route.calls.last.request.url.params["content"] == "true"
    assert new_grad.job_id == "4012345007"
    assert new_grad.title == "Software Engineer, New Grad"
    assert new_grad.location == "San Francisco, CA"
    assert new_grad.apply_url == "https://boards.greenhouse.io/acmerobotics/jobs/4012345007"
    assert new_grad.posted_at == datetime(2026, 10, 10, 13, tzinfo=UTC)
    assert new_grad.description_text == (
        "Acme builds warehouse robots & the software that runs them.\n\n"
        "What you'll do\n\n- Ship Python services\n\n- Own fleet telemetry"
    )
    assert senior.workplace is Workplace.REMOTE
    # Without a first_published date, the last update is the best guess.
    assert senior.posted_at == datetime(2026, 9, 2, 12, tzinfo=UTC)


async def test_greenhouse_probe(http: httpx.AsyncClient, respx_mock: respx.MockRouter) -> None:
    api = "https://boards-api.greenhouse.io/v1/boards"
    respx_mock.get(f"{api}/acmerobotics").respond(200, json=fixture("greenhouse_board.json"))
    respx_mock.get(f"{api}/nobody").respond(404, json={"status": 404, "error": "Not found"})

    board = await greenhouse.probe(http, "acmerobotics")
    assert board is not None
    assert board.company_name == "Acme Robotics"
    assert await greenhouse.probe(http, "nobody") is None


async def test_lever_postings_are_normalized(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    respx_mock.get("https://api.lever.co/v0/postings/widgetco").respond(
        200, json=fixture("lever_postings.json")
    )
    [job] = await fetch_jobs(http, AtsProvider.LEVER, "widgetco")

    assert job.job_id == "5ac21346-8e0c-4494-8e7a-3eb92ff77902"
    assert job.title == "Infrastructure Engineer II"
    assert job.workplace is Workplace.HYBRID
    assert job.apply_url.endswith("/apply")
    assert job.posted_at == datetime.fromtimestamp(1760000000, UTC)
    assert job.description_text == (
        "Widget Co is hiring an infrastructure engineer.\n\nRequirements\n\n"
        "- Kubernetes\n\n- Go or Rust\n\nWe sponsor visas."
    )


async def test_lever_falls_back_to_the_eu_host(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    respx_mock.get("https://api.lever.co/v0/postings/eurocorp").respond(404)
    respx_mock.get("https://api.eu.lever.co/v0/postings/eurocorp").respond(
        200, json=fixture("lever_postings.json")
    )
    assert len(await fetch_jobs(http, AtsProvider.LEVER, "eurocorp")) == 1
    assert await lever.probe(http, "eurocorp") is not None


async def test_lever_probe_misses_on_both_hosts(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    respx_mock.get(url__regex=r"https://api(\.eu)?\.lever\.co/v0/postings/nobody").respond(404)
    assert await lever.probe(http, "nobody") is None
    assert await fetch_jobs(http, AtsProvider.LEVER, "nobody") == []


async def test_ashby_skips_unlisted_jobs(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    route = respx_mock.get("https://api.ashbyhq.com/posting-api/job-board/lumen").respond(
        200, json=fixture("ashby_board.json")
    )
    [job] = await fetch_jobs(http, AtsProvider.ASHBY, "lumen")

    assert route.calls.last.request.url.params["includeCompensation"] == "true"
    assert job.title == "Machine Learning Engineer"
    assert job.workplace is Workplace.REMOTE
    assert job.description_text == "Train models."
    assert job.apply_url.endswith("/application")


async def test_smartrecruiters_paginates_and_loads_details_lazily(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    api = "https://api.smartrecruiters.com/v1/companies/Globex/postings"
    pages = respx_mock.get(api).mock(
        side_effect=[
            httpx.Response(200, json=fixture("smartrecruiters_page1.json")),
            httpx.Response(200, json=fixture("smartrecruiters_page2.json")),
        ]
    )
    jobs = await fetch_jobs(http, AtsProvider.SMARTRECRUITERS, "Globex")

    assert [j.title for j in jobs] == ["Data Engineer", "Software Engineer I", "Support Engineer"]
    assert [c.request.url.params["offset"] for c in pages.calls] == ["0", "2"]
    assert jobs[1].location == "Dallas, TX, United States"
    assert jobs[1].description_text is None
    assert jobs[2].workplace is Workplace.REMOTE

    respx_mock.get(f"{api}/744000000002").respond(200, json=fixture("smartrecruiters_detail.json"))
    detailed = await with_description(http, jobs[1])
    assert detailed.description_text == (
        "Job Description\nWrite Java services.\n\nQualifications\n- BS in CS"
    )
    assert detailed.apply_url.startswith("https://jobs.smartrecruiters.com/Globex/744000000002")


async def test_smartrecruiters_probe_treats_an_empty_board_as_a_miss(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    api = "https://api.smartrecruiters.com/v1/companies"
    respx_mock.get(f"{api}/Globex/postings").respond(
        200, json=fixture("smartrecruiters_page1.json")
    )
    respx_mock.get(f"{api}/nobody/postings").respond(
        200, json={"offset": 0, "limit": 1, "totalFound": 0, "content": []}
    )
    board = await smartrecruiters.probe(http, "Globex")
    assert board is not None
    assert board.company_name == "Globex Corporation"
    assert await smartrecruiters.probe(http, "nobody") is None


async def test_workday_searches_by_title(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    api = "https://initech.wd5.myworkdayjobs.com/wday/cxs/initech/External"
    search = respx_mock.post(f"{api}/jobs").respond(200, json=fixture("workday_jobs.json"))
    new_grad, senior = await workday.fetch_jobs(
        http, "initech|wd5|External", search="Software Engineer", now=NOW
    )

    body = json.loads(search.calls.last.request.content)
    assert body == {
        "appliedFacets": {},
        "limit": 20,
        "offset": 0,
        "searchText": "Software Engineer",
    }
    assert new_grad.job_id == "initech:Software-Engineer---New-Grad_R0145521"
    assert new_grad.apply_url == (
        "https://initech.wd5.myworkdayjobs.com/External/job/Seattle-WA/"
        "Software-Engineer---New-Grad_R0145521"
    )
    assert new_grad.posted_at == datetime(2026, 10, 17, 12, tzinfo=UTC)
    assert senior.location is None
    assert senior.posted_at is None

    respx_mock.get(f"{api}{new_grad.raw['externalPath']}").respond(
        200, json=fixture("workday_detail.json")
    )
    detailed = await with_description(http, new_grad)
    assert detailed.description_text == "Join Initech.\n\n- C++"
    assert detailed.workplace is Workplace.HYBRID


async def test_workday_pages_using_the_first_total(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    def page(n: int, total: int) -> httpx.Response:
        postings = [
            {"title": f"Role {i}", "externalPath": f"/job/X/Role_R{i}", "postedOn": "Posted Today"}
            for i in range(n)
        ]
        return httpx.Response(200, json={"total": total, "jobPostings": postings})

    route = respx_mock.post(
        "https://initech.wd5.myworkdayjobs.com/wday/cxs/initech/External/jobs"
    ).mock(side_effect=[page(20, 25), page(5, 0)])
    jobs = await fetch_jobs(http, AtsProvider.WORKDAY, "initech|wd5|External")

    assert len(jobs) == 25
    assert [json.loads(c.request.content)["offset"] for c in route.calls] == [0, 20]


async def test_workday_skips_a_posting_without_a_path(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    # Accenture's board once sent one posting with no externalPath, which failed the whole poll.
    first = [{"title": f"Role {i}", "externalPath": f"/job/X/Role_R{i}"} for i in range(19)]
    first.append({"title": "Role 19", "postedOn": "Posted Today"})
    last = [{"title": "Role 20", "externalPath": "/job/X/Role_R20"}]
    route = respx_mock.post(
        "https://initech.wd5.myworkdayjobs.com/wday/cxs/initech/External/jobs"
    ).mock(
        side_effect=[
            httpx.Response(200, json={"total": 21, "jobPostings": first}),
            httpx.Response(200, json={"total": 0, "jobPostings": last}),
        ]
    )
    jobs = await fetch_jobs(http, AtsProvider.WORKDAY, "initech|wd5|External")

    assert [j.title for j in jobs] == [*(f"Role {i}" for i in range(19)), "Role 20"]
    assert [json.loads(c.request.content)["offset"] for c in route.calls] == [0, 20]


async def test_workday_search_reports_when_pages_ran_out(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    def page(total: int) -> httpx.Response:
        postings = [
            {"title": f"Role {i}", "externalPath": f"/job/X/Role_R{i}", "postedOn": "Posted Today"}
            for i in range(workday.PAGE_SIZE)
        ]
        return httpx.Response(200, json={"total": total, "jobPostings": postings})

    respx_mock.post("https://initech.wd5.myworkdayjobs.com/wday/cxs/initech/External/jobs").mock(
        side_effect=[page(400), *[page(0)] * 4]
    )
    found = await workday.search_jobs(http, "initech|wd5|External", search="Engineer")

    assert (len(found.jobs), found.total, found.capped) == (100, 400, True)
    assert not workday.Search(found.jobs, 100).capped


async def test_workday_search_reads_only_the_pages_asked_for(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    postings = [
        {"title": f"Role {i}", "externalPath": f"/job/X/Role_R{i}", "postedOn": "Posted Today"}
        for i in range(workday.PAGE_SIZE)
    ]
    route = respx_mock.post(
        "https://initech.wd5.myworkdayjobs.com/wday/cxs/initech/External/jobs"
    ).respond(200, json={"total": 400, "jobPostings": postings})

    found = await workday.search_jobs(http, "initech|wd5|External", search="Engineer", pages=1)

    assert route.call_count == 1
    assert (len(found.jobs), found.total) == (workday.PAGE_SIZE, 400)


@pytest.mark.parametrize(
    ("title", "expected"),
    [
        ("Senior Engineer (React, GCP, Node)", "Senior Engineer"),
        ("Full Stack Engineer - 4 [Hybrid]", "Full Stack Engineer - 4"),
        ("Data Analyst", "Data Analyst"),
        (None, ""),
    ],
)
def test_workday_search_leaves_out_asides(title: str | None, expected: str) -> None:
    assert workday.search_text(title) == expected


async def test_workday_probe(http: httpx.AsyncClient, respx_mock: respx.MockRouter) -> None:
    api = "https://initech.wd5.myworkdayjobs.com/wday/cxs/initech"
    respx_mock.post(f"{api}/External/jobs").respond(200, json=fixture("workday_jobs.json"))
    respx_mock.post(f"{api}/Gone/jobs").respond(404, json={"errorCode": "S21"})
    respx_mock.post(f"{api}/Login/jobs").respond(200, html="<html>Sign in</html>")

    board = await workday.probe(http, "initech|wd5|External")
    assert board == Board(AtsProvider.WORKDAY, "initech|wd5|External")
    assert await workday.probe(http, "initech|wd5|Gone") is None
    # Discovery counts this as a miss, as it does any probe that isn't the API's JSON.
    with pytest.raises(json.JSONDecodeError):
        await workday.probe(http, "initech|wd5|Login")


@pytest.mark.parametrize("slug", ["initech", "initech|wd5", "initech||External"])
async def test_workday_rejects_malformed_slugs(http: httpx.AsyncClient, slug: str) -> None:
    with pytest.raises(ValueError, match="tenant"):
        await workday.fetch_jobs(http, slug)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Posted Today", NOW),
        ("Posted Yesterday", datetime(2026, 10, 19, 12, tzinfo=UTC)),
        ("Posted 12 Days Ago", datetime(2026, 10, 8, 12, tzinfo=UTC)),
        ("Posted 30+ Days Ago", None),
        ("", None),
    ],
)
def test_workday_posted_on(text: str, expected: datetime | None) -> None:
    assert workday.parse_posted_on(text, NOW) == expected


@pytest.mark.parametrize(
    ("markup", "expected"),
    [
        (None, None),
        ("", None),
        ("<p>a &amp; b</p>", "a & b"),
        ("&lt;p&gt;Tom &amp;amp; Jerry&lt;/p&gt;", "Tom & Jerry"),
        ("<style>p{}</style><p>One</p><p>Two</p>", "One\n\nTwo"),
        ("<div>  spaced \n   out </div>", "spaced\nout"),
    ],
)
def test_html_to_text(markup: str | None, expected: str | None) -> None:
    assert html_to_text(markup) == expected


CM = "jobs-childrensmercykc"
CM_HOST = f"https://{CM}.icims.com"
CS = "careers-commonspirit"
CS_HOST = f"https://{CS}.icims.com"


def icims_site(respx_mock: respx.MockRouter, host: str, robots: str) -> respx.Route:
    respx_mock.get(f"{host}/robots.txt").respond(200, text=icims_page(robots))
    return respx_mock.get(f"{host}/jobs/search")


async def test_icims_fetch_jobs_maps_fixture(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    icims_site(respx_mock, CM_HOST, "cm-robots.txt").respond(
        200, html=icims_page("cm-search-software-engineer.html")
    )
    data, systems = await fetch_jobs(http, AtsProvider.ICIMS, CM, search="software engineer")

    assert data.provider is AtsProvider.ICIMS
    assert data.slug == CM
    assert data.job_id == f"{CM}:39715"
    assert data.title == "Sr Data Engineer"
    assert data.location == "Kansas City, MO"
    assert data.apply_url == f"{CM_HOST}/jobs/39715/sr-data-engineer/job"
    assert (data.posted_at, data.description_text) == (None, None)
    assert systems.title == "IT Systems App Engineer"


async def test_icims_search_param_sent(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    route = icims_site(respx_mock, CM_HOST, "cm-robots.txt").respond(
        200, html=icims_page("cm-search-software-engineer.html")
    )
    await icims.fetch_jobs(http, CM, search="Software Engineer")

    assert dict(route.calls.last.request.url.params) == {
        "ss": "1",
        "searchKeyword": "Software Engineer",
        "in_iframe": "1",
    }


async def test_icims_pagination(http: httpx.AsyncClient, respx_mock: respx.MockRouter) -> None:
    route = icims_site(respx_mock, CM_HOST, "cm-robots.txt").mock(
        side_effect=[
            httpx.Response(200, html=icims_page("cm-search-all.html")),
            httpx.Response(200, html=icims_page("cm-search-page2.html")),
            httpx.Response(200, html=icims_page("cm-search-nurse-page2.html")),
        ]
    )
    found = await icims.search_jobs(http, CM)

    assert [c.request.url.params.get("pr") for c in route.calls] == [None, "1", "2"]
    assert len(found.jobs) == 108
    assert len({job.job_id for job in found.jobs}) == 108
    assert not found.capped


async def test_icims_pagination_stops_at_max_pages(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    route = icims_site(respx_mock, CM_HOST, "cm-robots.txt").respond(
        200, html=icims_page("cm-search-page2.html")
    )
    found = await icims.search_jobs(http, CM, search="nurse")

    assert len(route.calls) == icims.MAX_PAGES
    assert {c.request.url.params["searchKeyword"] for c in route.calls} == {"nurse"}
    assert len(found.jobs) == 50
    assert found.capped


async def test_icims_sitemap_fallback(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    icims_site(respx_mock, CS_HOST, "commonspirit-robots.txt").respond(
        200, html=icims_page("commonspirit-search-software-engineer.html")
    )
    sitemap = respx_mock.get(f"{CS_HOST}/sitemap.xml").respond(
        200,
        text=icims_page("commonspirit-sitemap.xml"),
        headers={"content-type": "application/xml"},
    )

    (job,) = await icims.fetch_jobs(http, CS, search="Integration Engineer (Epic)")
    assert job.job_id == f"{CS}:492054"
    assert job.title == "Sr Epic Bridges Integration Engineer"
    assert job.apply_url == f"{CS_HOST}/jobs/492054/sr-epic-bridges-integration-engineer/job"
    assert job.description_text is None

    analysts = await icims.fetch_jobs(http, CS, search="Sr. Financial Analyst")
    assert [j.title for j in analysts] == ["Sr Financial Analyst"]
    assert len(sitemap.calls) == 2


async def test_icims_empty_search_is_not_a_fallback(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    empty = re.sub(
        r'<li class="iCIMS_JobCardItem">.*?</li>\s*(?=<li|</ul>)',
        "",
        icims_page("cm-search-software-engineer.html"),
        flags=re.S,
    )
    assert "iCIMS_JobCardItem" not in empty
    icims_site(respx_mock, CM_HOST, "cm-robots.txt").respond(200, html=empty)
    sitemap = respx_mock.get(f"{CM_HOST}/sitemap.xml")

    assert await icims.fetch_jobs(http, CM, search="Astronaut") == []
    assert not sitemap.calls


async def test_icims_details_from_json_ld(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    respx_mock.get(f"{CM_HOST}/robots.txt").respond(200, text=icims_page("cm-robots.txt"))
    respx_mock.get(f"{CS_HOST}/robots.txt").respond(200, text=icims_page("commonspirit-robots.txt"))
    detail = respx_mock.get(f"{CM_HOST}/jobs/39715/sr-data-engineer/job").respond(
        200, html=icims_page("cm-detail.html")
    )
    respx_mock.get(f"{CS_HOST}/jobs/492054/sr-epic-bridges-integration-engineer/job").respond(
        200, html=icims_page("commonspirit-detail.html")
    )
    respx_mock.get(f"{CS_HOST}/jobs/475321/gone/job").respond(410)

    data = await with_description(
        http, icims.job_from_url(CM, f"{CM_HOST}/jobs/39715/sr-data-engineer/job")
    )
    assert detail.calls.last.request.url.params["in_iframe"] == "1"
    assert data.description_text
    assert data.description_text.startswith("Thanks for your interest in Children's Mercy!")
    assert data.posted_at == datetime(2026, 10, 14, 4, tzinfo=UTC)
    assert data.location == "Kansas City, MO"
    assert data.title == "Sr Data Engineer"

    remote = icims.job_from_url(
        CS, f"{CS_HOST}/jobs/492054/sr-epic-bridges-integration-engineer/job"
    )
    remote = await icims.fetch_details(http, remote)
    # Every address part is "UNAVAILABLE", which is no location at all.
    assert remote.location is None
    assert remote.workplace is Workplace.REMOTE
    assert remote.posted_at == datetime(2026, 10, 5, 7, tzinfo=UTC)

    with pytest.raises(httpx.HTTPStatusError):
        await icims.fetch_details(http, icims.job_from_url(CS, f"{CS_HOST}/jobs/475321/gone/job"))


async def test_icims_probe(http: httpx.AsyncClient, respx_mock: respx.MockRouter) -> None:
    icims_site(respx_mock, CM_HOST, "cm-robots.txt").respond(
        200, html=icims_page("cm-search-all.html")
    )
    respx_mock.get("https://careers-nobody.icims.com/robots.txt").respond(404)
    respx_mock.get("https://careers-nobody.icims.com/jobs/search").respond(
        404, html="gone: careers-nobody.icims.com"
    )

    assert await icims.probe(http, CM) == Board(AtsProvider.ICIMS, CM, "Children's Mercy KC")
    assert await icims.probe(http, "careers-nobody") is None


async def test_icims_respects_robots(http: httpx.AsyncClient, respx_mock: respx.MockRouter) -> None:
    respx_mock.get(f"{CM_HOST}/robots.txt").respond(
        200, text="User-agent: *\nDisallow: /jobs/search\n"
    )
    search = respx_mock.get(f"{CM_HOST}/jobs/search")

    with pytest.raises(RefusedHost):
        await icims.fetch_jobs(http, CM, search="nurse")
    assert not search.calls


@pytest.mark.parametrize("slug", ["www", "acme.example", "", "careers acme"])
async def test_icims_rejects_malformed_slugs(http: httpx.AsyncClient, slug: str) -> None:
    with pytest.raises(ValueError, match="icims"):
        await icims.fetch_jobs(http, slug)


async def test_providers_without_a_client_cannot_be_listed(http: httpx.AsyncClient) -> None:
    provider = AtsProvider.OTHER
    with pytest.raises(ValueError, match="no client"):
        await fetch_jobs(http, provider, "acme")
    with pytest.raises(ValueError, match="listed whole"):
        await fetch_board(http, provider, "acme")
    assert provider not in CLIENTS


async def test_icims_redirect_to_a_disallowed_page_is_not_followed(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    icims_site(respx_mock, CM_HOST, "cm-robots.txt").respond(
        302, headers={"location": "/jobs/login?redirect=search"}
    )
    login = respx_mock.get(f"{CM_HOST}/jobs/login")

    with pytest.raises(RefusedHost, match="robots"):
        await icims.fetch_jobs(http, CM, search="nurse")
    assert not login.calls


async def test_icims_off_host_redirect_asks_that_hosts_robots(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    route = icims_site(respx_mock, CM_HOST, "cm-robots.txt")
    route.respond(302, headers={"location": "https://elsewhere.example/jobs"})
    respx_mock.get("https://elsewhere.example/robots.txt").respond(
        200, text="User-agent: *\nDisallow: /\n"
    )
    elsewhere = respx_mock.get("https://elsewhere.example/jobs")

    with pytest.raises(RefusedHost):
        await icims.fetch_jobs(http, CM, search="nurse")
    assert not elsewhere.calls

    route.respond(302, headers={"location": "https://www.linkedin.com/jobs/view/1"})
    linkedin = respx_mock.get(url__startswith="https://www.linkedin.com/")
    with pytest.raises(RefusedHost):
        await icims.fetch_jobs(http, CM, search="nurse")
    assert not linkedin.calls


async def test_icims_follows_an_allowed_redirect(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    respx_mock.get(f"{CM_HOST}/robots.txt").respond(200, text=icims_page("cm-robots.txt"))

    def reply(request: httpx.Request) -> httpx.Response:
        if "pr" not in request.url.params:
            moved = f"{CM_HOST}/jobs/search?ss=1&searchKeyword=nurse&pr=0"
            return httpx.Response(301, headers={"location": moved})
        return httpx.Response(200, html=icims_page("cm-search-software-engineer.html"))

    route = respx_mock.get(f"{CM_HOST}/jobs/search").mock(side_effect=reply)

    assert len(await icims.fetch_jobs(http, CM, search="nurse")) == 2
    assert len(route.calls) == 2


async def test_icims_follows_a_redirect_to_another_page_and_host(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    # The other career sites stop at hops like these: SuccessFactors at /errorpage, Taleo at
    # any other page.
    icims_site(respx_mock, CM_HOST, "cm-robots.txt").respond(
        302, headers={"location": "/errorpage/?errortype=Exception"}
    )
    respx_mock.get(f"{CM_HOST}/errorpage/").respond(
        302, headers={"location": "https://elsewhere.example/jobs"}
    )
    their_robots = respx_mock.get("https://elsewhere.example/robots.txt").respond(404)
    elsewhere = respx_mock.get("https://elsewhere.example/jobs").respond(
        200, html=icims_page("cm-search-software-engineer.html")
    )

    assert len(await icims.fetch_jobs(http, CM, search="nurse")) == 2
    assert len(their_robots.calls) == 1
    assert len(elsewhere.calls) == 1


async def test_icims_redirect_to_a_blocked_platform_is_refused_as_blocked(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    icims_site(respx_mock, CM_HOST, "cm-robots.txt").respond(
        302, headers={"location": "https://www.linkedin.com/jobs/view/1"}
    )

    # Not the robots.txt refusal any other host would get.
    with pytest.raises(BlockedHostError) as raised:
        await icims.fetch_jobs(http, CM, search="nurse")
    assert str(raised.value) == (
        "refusing to contact www.linkedin.com: Teky never talks to that platform"
    )


async def test_icims_gives_up_on_a_redirect_loop(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    route = icims_site(respx_mock, CM_HOST, "cm-robots.txt").respond(
        302, headers={"location": "/jobs/search?ss=1"}
    )

    with pytest.raises(RefusedHost) as raised:
        await icims.fetch_jobs(http, CM, search="nurse")
    assert str(raised.value) == f"refusing to contact {CM}.icims.com: too many redirects"
    # The first request and five hops.
    assert len(route.calls) == 6


async def test_icims_one_site_reads_robots_and_sitemap_once(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    robots = respx_mock.get(f"{CS_HOST}/robots.txt").respond(
        200, text=icims_page("commonspirit-robots.txt")
    )
    respx_mock.get(f"{CS_HOST}/jobs/search").respond(
        200, html=icims_page("commonspirit-search-software-engineer.html")
    )
    sitemap = respx_mock.get(f"{CS_HOST}/sitemap.xml").respond(
        200, text=icims_page("commonspirit-sitemap.xml")
    )
    site = icims.Site(http, CS)

    found = [
        len(await icims.fetch_jobs(http, CS, search=query, site=site))
        for query in ("Integration Engineer", "Financial Analyst", "Astronaut", "CT Technologist")
    ]

    assert found[0] == 1
    assert found[1] == 2
    assert found[2] == 0
    assert found[3] > 0
    assert len(sitemap.calls) == 1
    assert len(robots.calls) == 1


async def test_icims_refuses_an_oversized_sitemap(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(icims, "MAX_SITEMAP_BYTES", 1000)
    icims_site(respx_mock, CS_HOST, "commonspirit-robots.txt").respond(
        200, html=icims_page("commonspirit-search-software-engineer.html")
    )
    respx_mock.get(f"{CS_HOST}/sitemap.xml").respond(
        200, text=icims_page("commonspirit-sitemap.xml")
    )

    with pytest.raises(ValueError, match="sitemap"):
        await icims.fetch_jobs(http, CS, search="Analyst")


async def test_icims_keeps_escapes_in_job_addresses(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    job = icims.job_from_url(CS, f"{CS_HOST}/jobs/7/step-down%2c-weekends%3f/job")
    assert job is not None
    assert job.title == "Step Down, Weekends?"
    assert job.apply_url == f"{CS_HOST}/jobs/7/step-down%2c-weekends%3f/job"

    respx_mock.get(f"{CS_HOST}/robots.txt").respond(404)
    detail = respx_mock.get(url__startswith=f"{CS_HOST}/jobs/7/").respond(
        200, html=icims_page("commonspirit-detail.html")
    )
    await icims.fetch_details(http, job)
    assert detail.calls.last.request.url.raw_path == (
        b"/jobs/7/step-down%2c-weekends%3f/job?in_iframe=1"
    )


ORNL = "jobs.ornl.gov"
ORNL_HOST = f"https://{ORNL}"
BCM = "jobs.bcm.edu"
BCM_HOST = f"https://{BCM}"


def sf_site(respx_mock: respx.MockRouter, host: str, robots: str) -> respx.Route:
    respx_mock.get(f"{host}/robots.txt").respond(200, text=sf_page(robots))
    return respx_mock.get(f"{host}/search/")


async def test_successfactors_fetch_jobs_maps_fixture(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    sf_site(respx_mock, ORNL_HOST, "ornl-robots.txt").respond(
        200, html=sf_page("ornl-search-software-engineer.html").replace("of <b>133", "of <b>25")
    )
    jobs = await fetch_jobs(http, AtsProvider.SUCCESSFACTORS, ORNL, search="software engineer")

    assert len(jobs) == 25
    hpc = jobs[0]
    assert hpc.provider is AtsProvider.SUCCESSFACTORS
    assert hpc.slug == ORNL
    assert hpc.job_id == f"{ORNL}:1396765700"
    assert hpc.title == "HPC Software Engineer"
    assert hpc.location == "Oak Ridge, TN"
    assert hpc.apply_url == f"{ORNL_HOST}/job/Oak-Ridge-HPC-Software-Engineer-TN-37830/1396765700/"
    assert hpc.posted_at == datetime(2026, 10, 27, tzinfo=UTC)
    assert hpc.description_text is None
    assert "DevSecOps - Classified Compute" in [job.title for job in jobs]


async def test_successfactors_search_param_sent(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    route = sf_site(respx_mock, ORNL_HOST, "ornl-robots.txt").respond(
        200, html=sf_page("ornl-search-software-engineer.html").replace("of <b>133", "of <b>25")
    )
    await successfactors.fetch_jobs(http, ORNL, search="Software Engineer (Python)")

    assert dict(route.calls.last.request.url.params) == {
        "q": "Software Engineer",
        "locationsearch": "",
    }


async def test_successfactors_pagination(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    def total(html: str) -> str:
        return html.replace("of <b>133", "of <b>50")

    route = sf_site(respx_mock, ORNL_HOST, "ornl-robots.txt").mock(
        side_effect=[
            httpx.Response(200, html=total(sf_page("ornl-search-software-engineer.html"))),
            httpx.Response(200, html=total(sf_page("ornl-search-software-engineer-page2.html"))),
        ]
    )
    found = await successfactors.search_jobs(http, ORNL, search="software engineer")

    assert [c.request.url.params.get("startrow") for c in route.calls] == [None, "25"]
    assert len({job.job_id for job in found.jobs}) == 50
    assert not found.capped


async def test_successfactors_pagination_stops_at_max_pages(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    route = sf_site(respx_mock, ORNL_HOST, "ornl-robots.txt").respond(
        200, html=sf_page("ornl-search-page2.html")
    )
    found = await successfactors.search_jobs(http, ORNL, search="engineer")

    assert len(route.calls) == successfactors.MAX_PAGES
    assert [c.request.url.params.get("startrow") for c in route.calls][1:3] == ["25", "50"]
    assert len(found.jobs) == 25
    assert found.capped


@pytest.mark.parametrize("page", ["ornl-search-noresults.html", "ornl-search-beyond-end.html"])
async def test_successfactors_no_results_page_is_empty(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter, page: str
) -> None:
    # The site answers a search with no hits by listing its newest jobs instead.
    route = sf_site(respx_mock, ORNL_HOST, "ornl-robots.txt").respond(200, html=sf_page(page))
    sitemap = respx_mock.get(f"{ORNL_HOST}/sitemap.xml")

    found = await successfactors.search_jobs(http, ORNL, search="Zzqxqnonexistent")

    assert found.jobs == []
    assert not found.capped
    assert len(route.calls) == 1
    assert not sitemap.calls

    # Sites in other languages word it differently, but mark it the same way.
    translated = sf_page(page).replace(
        "There are currently no open positions matching", "Aucun poste ne correspond à"
    )
    route.respond(200, html=translated)
    assert await successfactors.fetch_jobs(http, ORNL, search="Zzqxqnonexistent") == []


async def test_successfactors_pages_on_full_pages_without_a_total(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    def untotalled(name: str) -> httpx.Response:
        return httpx.Response(200, html=sf_page(name).replace("Results <b>", "Showing <b>"))

    route = sf_site(respx_mock, ORNL_HOST, "ornl-robots.txt").mock(
        side_effect=[
            untotalled("ornl-search-software-engineer.html"),
            untotalled("ornl-search-software-engineer-page2.html"),
            untotalled("ornl-search-beyond-end.html"),
        ]
    )
    found = await successfactors.search_jobs(http, ORNL, search="software engineer")

    assert [c.request.url.params.get("startrow") for c in route.calls] == [None, "25", "50"]
    assert len(found.jobs) == 50
    assert not found.capped


async def test_successfactors_stops_paging_past_the_relevant_rows(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    # Results come best match first, so a page where no title shares a word with the search
    # means the rest are noise.
    route = sf_site(respx_mock, ORNL_HOST, "ornl-robots.txt").mock(
        side_effect=[
            httpx.Response(200, html=sf_page("ornl-search-software-engineer.html")),
            httpx.Response(200, html=sf_page("ornl-search-software-engineer-page2.html")),
            httpx.Response(200, html=sf_page("ornl-search-software-engineer-page2.html")),
        ]
    )
    found = await successfactors.search_jobs(http, ORNL, search="Bioengineer")

    assert len(route.calls) == 2
    assert "Automation Bioengineer" in [job.title for job in found.jobs]
    assert not found.capped


async def test_successfactors_search_on_another_kind_of_site_fails(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    sf_site(respx_mock, ORNL_HOST, "ornl-robots.txt").respond(
        200, html='<html><body><div id="root"></div><script src="/app.js"></script></body></html>'
    )
    sitemap = respx_mock.get(f"{ORNL_HOST}/sitemap.xml")

    with pytest.raises(ValueError, match="successfactors"):
        await successfactors.fetch_jobs(http, ORNL, search="nurse")
    assert not sitemap.calls


async def test_successfactors_sitemap_fallback(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    search = sf_site(respx_mock, BCM_HOST, "bcm-robots.txt").respond(
        200, html=sf_page("bcm-search-software-engineer.html")
    )
    sitemap = respx_mock.get(f"{BCM_HOST}/sitemap.xml").respond(
        200, text=sf_page("bcm-sitemap.xml"), headers={"content-type": "application/xml"}
    )
    site = successfactors.Site(http, BCM)

    (job,) = await successfactors.fetch_jobs(http, BCM, search="Financial Analyst", site=site)
    assert job.job_id == f"{BCM}:1446842700"
    # Nothing marks where the city that starts the address ends, so it stays in the title.
    assert (job.title, job.location) == ("Houston Financial Analyst", None)
    assert job.apply_url == f"{BCM_HOST}/job/Houston-Financial-Analyst-TX-77001/1446842700/"
    assert job.description_text is None
    # Until its own page is read, the title with the city in it is too far off to link to.
    alert = posting(company_name="Baylor", title="Financial Analyst", location="Houston, TX")
    assert resolve(alert, await successfactors.fetch_jobs(http, BCM, site=site)).job is None

    (lead,) = await successfactors.fetch_jobs(http, BCM, search="Automation Engineer", site=site)
    assert lead.title == "Houston Lead, Automation Engineer"
    assert await successfactors.fetch_jobs(http, BCM, search="Astronaut", site=site) == []
    assert len(search.calls) == 1
    assert len(sitemap.calls) == 1


async def test_successfactors_sitemap_titles_keep_every_word(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    sf_site(respx_mock, BCM_HOST, "bcm-robots.txt").respond(
        200, html=sf_page("bcm-search-all.html")
    )
    entries = "".join(
        f"<url><loc>{BCM_HOST}/job/Austin-Senior-{role}-TX-78701/{n}/</loc></url>"
        for n, role in enumerate(["Software-Engineer", "Data-Analyst", "Product-Manager"], 1)
    )
    respx_mock.get(f"{BCM_HOST}/sitemap.xml").respond(200, text=f"<urlset>{entries}</urlset>")

    jobs = await successfactors.fetch_jobs(http, BCM, search="Senior")

    assert [(job.title, job.location) for job in jobs] == [
        ("Austin Senior Software Engineer", None),
        ("Austin Senior Data Analyst", None),
        ("Austin Senior Product Manager", None),
    ]


async def test_successfactors_reads_a_feed_shaped_sitemap(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    sf_site(respx_mock, ORNL_HOST, "ornl-robots.txt").respond(
        200, html=sf_page("bcm-search-all.html")
    )
    respx_mock.get(f"{ORNL_HOST}/sitemap.xml").respond(200, text=sf_page("ornl-sitemap.xml"))

    jobs = await successfactors.fetch_jobs(http, ORNL, search="Administrative Associate")

    assert [(job.job_id, job.title, job.location) for job in jobs] == [
        (f"{ORNL}:1448660200", "Administrative Associate", "Oak Ridge, TN")
    ]
    assert jobs[0].apply_url == (
        f"{ORNL_HOST}/job/Oak-Ridge-Administrative-Associate-TN-37830/1448660200/"
    )


async def test_successfactors_refuses_an_oversized_sitemap(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(successfactors, "MAX_SITEMAP_BYTES", 1000)
    sf_site(respx_mock, BCM_HOST, "bcm-robots.txt").respond(
        200, html=sf_page("bcm-search-all.html")
    )
    respx_mock.get(f"{BCM_HOST}/sitemap.xml").respond(200, text=sf_page("bcm-sitemap.xml"))

    with pytest.raises(ValueError, match="sitemap"):
        await successfactors.fetch_jobs(http, BCM, search="Analyst")


async def test_successfactors_details_from_microdata(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    respx_mock.get(f"{ORNL_HOST}/robots.txt").respond(200, text=sf_page("ornl-robots.txt"))
    respx_mock.get(f"{BCM_HOST}/robots.txt").respond(200, text=sf_page("bcm-robots.txt"))
    ornl_path = "/job/Oak-Ridge-Data-Systems-Software-Engineer-TN-37830/1413663100/"
    respx_mock.get(f"{ORNL_HOST}{ornl_path}").respond(200, html=sf_page("ornl-detail.html"))
    canonical = "/job/Houston-Financial-Analyst-TX-77001/26116-en_US/"
    respx_mock.get(f"{BCM_HOST}/job/Houston-Financial-Analyst-TX-77001/1446842700/").respond(
        302, headers={"location": canonical}
    )
    respx_mock.get(f"{BCM_HOST}{canonical}").respond(200, html=sf_page("bcm-detail.html"))
    gone = "/job/Oak-Ridge-Nothing-TN-37830/1000000001/"
    respx_mock.get(f"{ORNL_HOST}{gone}").respond(
        302, headers={"location": "/errorpage/?errortype=Exception"}
    )
    error_page = respx_mock.get(f"{ORNL_HOST}/errorpage/")

    ornl = successfactors.job_from_url(ORNL, ornl_path)
    assert ornl is not None
    data = await with_description(http, ornl)
    assert data.title == "Data Systems Software Engineer"
    assert data.description_text
    assert data.description_text.startswith("Requisition Id 16858")
    assert data.posted_at == datetime(2026, 11, 3, 8, tzinfo=UTC)
    assert data.location == "Oak Ridge, TN"
    assert data.raw["detail"]["validThrough"] == "Tue Nov 17 05:00:00 UTC 2026"

    bcm = successfactors.job_from_url(
        BCM, f"{BCM_HOST}/job/Houston-Financial-Analyst-TX-77001/1446842700/"
    )
    assert bcm is not None
    bcm = await successfactors.fetch_details(http, bcm)
    assert bcm.job_id == f"{BCM}:1446842700"
    assert bcm.title == "Financial Analyst"
    assert bcm.description_text
    assert "not eligible for visa sponsorship" in bcm.description_text
    assert bcm.posted_at is None

    closed = successfactors.job_from_url(ORNL, gone)
    assert closed is not None
    with pytest.raises(httpx.HTTPStatusError) as raised:
        await successfactors.fetch_details(http, closed)
    assert raised.value.response.status_code == 404
    assert not error_page.calls


async def test_successfactors_probe(http: httpx.AsyncClient, respx_mock: respx.MockRouter) -> None:
    sf_site(respx_mock, ORNL_HOST, "ornl-robots.txt").respond(
        200, html=sf_page("ornl-search-all.html")
    )
    sf_site(respx_mock, BCM_HOST, "bcm-robots.txt").respond(
        200, html=sf_page("bcm-search-all.html")
    )
    respx_mock.get("https://careers.acme.example/robots.txt").respond(404)
    respx_mock.get("https://careers.acme.example/search/").respond(
        302, headers={"location": "/?q="}
    )
    respx_mock.get("https://careers.acme.example/").respond(200, html="<h1>Careers</h1>")

    assert await CLIENTS[AtsProvider.SUCCESSFACTORS].probe(http, ORNL) == Board(
        AtsProvider.SUCCESSFACTORS, ORNL, "Oak Ridge National Laboratory"
    )
    assert await successfactors.probe(http, BCM) == Board(
        AtsProvider.SUCCESSFACTORS, BCM, "Baylor College of Medicine"
    )
    assert await successfactors.probe(http, "careers.acme.example") is None


async def test_successfactors_respects_robots(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    respx_mock.get(f"{ORNL_HOST}/robots.txt").respond(
        200, text="User-agent: *\nDisallow: /search/\n"
    )
    search = respx_mock.get(f"{ORNL_HOST}/search/")

    with pytest.raises(RefusedHost):
        await successfactors.fetch_jobs(http, ORNL, search="nurse")
    assert not search.calls


async def test_successfactors_redirects_are_asked_about_each_hop(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    route = sf_site(respx_mock, ORNL_HOST, "ornl-robots.txt")
    route.respond(302, headers={"location": "/talentcommunity/subscribe/"})
    subscribe = respx_mock.get(f"{ORNL_HOST}/talentcommunity/subscribe/")
    with pytest.raises(RefusedHost, match="robots"):
        await successfactors.fetch_jobs(http, ORNL, search="nurse")
    assert not subscribe.calls

    route.respond(302, headers={"location": "https://elsewhere.example/jobs"})
    respx_mock.get("https://elsewhere.example/robots.txt").respond(
        200, text="User-agent: *\nDisallow: /\n"
    )
    elsewhere = respx_mock.get("https://elsewhere.example/jobs")
    with pytest.raises(RefusedHost):
        await successfactors.fetch_jobs(http, ORNL, search="nurse")
    assert not elsewhere.calls

    route.respond(302, headers={"location": "https://www.linkedin.com/jobs/view/1"})
    linkedin = respx_mock.get(url__startswith="https://www.linkedin.com/")
    with pytest.raises(RefusedHost):
        await successfactors.fetch_jobs(http, ORNL, search="nurse")
    assert not linkedin.calls


async def test_successfactors_redirect_to_a_blocked_platform_is_refused_as_blocked(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    sf_site(respx_mock, ORNL_HOST, "ornl-robots.txt").respond(
        302, headers={"location": "https://www.linkedin.com/jobs/view/1"}
    )

    # Not the robots.txt refusal any other host would get.
    with pytest.raises(BlockedHostError) as raised:
        await successfactors.fetch_jobs(http, ORNL, search="nurse")
    assert str(raised.value) == (
        "refusing to contact www.linkedin.com: Teky never talks to that platform"
    )


async def test_successfactors_gives_up_on_a_redirect_loop(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    route = sf_site(respx_mock, ORNL_HOST, "ornl-robots.txt").respond(
        302, headers={"location": "/search/?q=nurse"}
    )

    with pytest.raises(RefusedHost) as raised:
        await successfactors.fetch_jobs(http, ORNL, search="nurse")
    assert str(raised.value) == f"refusing to contact {ORNL}: too many redirects"
    # The first request and five hops.
    assert len(route.calls) == 6


@pytest.mark.parametrize(
    "slug",
    [
        "",
        "ornl",
        "jobs.ornl.gov/search",
        "career4.successfactors.com",
        "career5.sapsf.com",
        "career5.successfactors.eu",
        "www.linkedin.com",
    ],
)
async def test_successfactors_rejects_slugs_that_are_not_an_employers_host(
    http: httpx.AsyncClient, slug: str
) -> None:
    with pytest.raises(ValueError, match="successfactors"):
        await successfactors.fetch_jobs(http, slug)


async def test_successfactors_is_searched_not_listed_whole(http: httpx.AsyncClient) -> None:
    with pytest.raises(ValueError, match="listed whole"):
        await fetch_board(http, AtsProvider.SUCCESSFACTORS, ORNL)


THR = "texashealth|ex3"
THR_HOST = "https://texashealth.taleo.net"
TEXTRON = "textron|textron"
TEXTRON_HOST = "https://textron.taleo.net"


def taleo_results(name: str, *, total: int | None = None) -> httpx.Response:
    data = fixture(f"taleo/{name}")
    if total is not None:
        data["pagingData"]["totalCount"] = total
    return httpx.Response(200, json=data)


def taleo_site(respx_mock: respx.MockRouter, host: str, section: str, page: str) -> respx.Route:
    respx_mock.get(f"{host}/robots.txt").respond(404, html=taleo_page("robots-404.html"))
    respx_mock.get(f"{host}/careersection/{section}/jobsearch.ftl").respond(
        200, html=taleo_page(page)
    )
    return respx_mock.post(f"{host}/careersection/rest/jobboard/searchjobs")


def thr_site(respx_mock: respx.MockRouter) -> respx.Route:
    return taleo_site(respx_mock, THR_HOST, "ex3", "thr-jobsearch.html")


def taleo_job(
    slug: str, job_id: str, title: str = "Analyst", *, contest_no: str | None = None
) -> AtsJob:
    tenant, section = slug.split("|")
    return AtsJob(
        provider=AtsProvider.TALEO,
        slug=slug,
        job_id=f"{slug}:{job_id}",
        title=title,
        location=None,
        workplace=Workplace.UNKNOWN,
        description_text=None,
        apply_url=(
            f"https://{tenant}.taleo.net/careersection/{section}/jobdetail.ftl"
            f"?job={contest_no or job_id}&lang=en"
        ),
        posted_at=None,
    )


async def test_taleo_fetch_jobs_maps_fixture(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    thr_site(respx_mock).mock(return_value=taleo_results("thr-search-software-engineer.json"))
    (job,) = await fetch_jobs(http, AtsProvider.TALEO, THR, search="software engineer")

    assert job.provider is AtsProvider.TALEO
    assert job.slug == THR
    assert job.job_id == f"{THR}:709222"
    assert job.title == "Field Service Technician II Full Time"
    assert job.location == "Arlington"
    # The public address of a job carries its contest number; the id stays the job's key.
    assert job.apply_url == f"{THR_HOST}/careersection/ex3/jobdetail.ftl?job=26011722&lang=en"
    assert job.other_urls == (f"{THR_HOST}/careersection/ex3/jobdetail.ftl?job=709222&lang=en",)
    assert job.posted_at == datetime(2026, 11, 5, tzinfo=UTC)
    assert job.description_text is None
    assert job.raw["contest_no"] == "26011722"


async def test_taleo_reads_another_tenants_dates_and_places(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    taleo_site(respx_mock, TEXTRON_HOST, "textron", "textron-jobsearch.html").mock(
        return_value=taleo_results("textron-search-software-engineer.json", total=25)
    )
    jobs = await taleo.fetch_jobs(http, TEXTRON, search="software engineer")

    assert len(jobs) == 25
    first = jobs[0]
    assert first.job_id == f"{TEXTRON}:1546202"
    assert first.title == "Manufacturing Engineer II"
    assert first.location == "New Orleans, Louisiana"
    assert first.posted_at == datetime(2026, 11, 9, tzinfo=UTC)
    assert first.raw["contest_no"] == "346163"


async def test_taleo_search_param_sent(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    route = thr_site(respx_mock).mock(
        return_value=taleo_results("thr-search-software-engineer.json")
    )
    await taleo.fetch_jobs(http, THR, search="Software Engineer (Python)")

    request = route.calls.last.request
    assert dict(request.url.params) == {"lang": "en", "portal": "12100020897"}
    # Without one of these headers the search answers 500.
    assert request.headers["tz"] == "GMT-06:00"
    assert request.headers["tzname"] == "America/Chicago"
    assert request.headers["content-type"] == "application/json"
    body = json.loads(request.content)
    assert body["fieldData"] == {"fields": {"KEYWORD": "Software Engineer"}, "valid": True}
    assert body["pageNo"] == 1
    # The multi-line layout drops the posting date on some tenants.
    assert body["multilineEnabled"] is False
    assert body["sortingSelection"] == {
        "sortBySelectionParam": "1",
        "ascendingSortingOrder": "false",
    }


async def test_taleo_pagination(http: httpx.AsyncClient, respx_mock: respx.MockRouter) -> None:
    route = thr_site(respx_mock).mock(
        side_effect=[
            taleo_results("thr-search-all.json", total=50),
            taleo_results("thr-search-page2.json", total=50),
        ]
    )
    found = await taleo.search_jobs(http, THR, search="nurse")

    assert [json.loads(c.request.content)["pageNo"] for c in route.calls] == [1, 2]
    assert len({job.job_id for job in found.jobs}) == 50
    assert not found.capped
    # The section page, for its portal number, is read once for all the pages.
    paths = [call.request.url.path for call in respx_mock.calls]
    assert paths.count("/careersection/ex3/jobsearch.ftl") == 1


async def test_taleo_stops_at_the_total_not_at_an_empty_page(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    # A page past the end still comes back with rows, so only the count says where to stop.
    route = thr_site(respx_mock).mock(
        side_effect=[
            taleo_results("thr-search-all.json", total=37),
            taleo_results("thr-search-beyond-end.json", total=37),
            taleo_results("thr-search-beyond-end.json", total=37),
        ]
    )
    found = await taleo.search_jobs(http, THR, search="nurse")

    assert len(route.calls) == 2
    assert len(found.jobs) == 37
    assert not found.capped


async def test_taleo_pagination_stops_at_max_pages(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    route = thr_site(respx_mock).mock(return_value=taleo_results("thr-search-nurse.json"))
    found = await taleo.search_jobs(http, THR, search="nurse")

    assert [json.loads(c.request.content)["pageNo"] for c in route.calls] == list(
        range(1, taleo.MAX_PAGES + 1)
    )
    assert len(found.jobs) == 25
    assert found.capped


async def test_taleo_no_results(http: httpx.AsyncClient, respx_mock: respx.MockRouter) -> None:
    route = thr_site(respx_mock).mock(return_value=taleo_results("thr-search-noresults.json"))
    found = await taleo.search_jobs(http, THR, search="Zzqxqnonexistent")

    assert found.jobs == []
    assert not found.capped
    assert len(route.calls) == 1


async def test_taleo_an_empty_page_ends_the_search_whatever_the_total(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    route = thr_site(respx_mock).mock(
        side_effect=[
            taleo_results("thr-search-all.json"),
            taleo_results("thr-search-noresults.json", total=862),
        ]
    )
    found = await taleo.search_jobs(http, THR, search="nurse")

    assert len(route.calls) == 2
    assert len(found.jobs) == 25
    assert not found.capped


async def test_taleo_reads_rows_in_another_layout(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    # Columns are the tenant's choice: here a schedule sits before the place and the date is
    # blank, and fewer rows came back than the total promised.
    taleo_site(respx_mock, TEXTRON_HOST, "textron", "textron-jobsearch.html").mock(
        return_value=taleo_results("textron-search-analyst-multiline.json")
    )
    jobs = await taleo.fetch_jobs(http, TEXTRON, search="analyst")

    assert len(jobs) == 17
    assert jobs[1].title == "Analyste financier /Financial Analyst"
    assert jobs[1].location == "Mirabel, Quebec, CA"
    assert jobs[1].posted_at is None


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Nov 9, 2026", datetime(2026, 11, 9, tzinfo=UTC)),
        ("11/09/2026", datetime(2026, 11, 9, tzinfo=UTC)),
        ("Nov 9, 2026, 2:11:20 PM", datetime(2026, 11, 9, 14, 11, 20, tzinfo=UTC)),
        ("11/04/2026, 6:26:38\u202fAM", datetime(2026, 11, 4, 6, 26, 38, tzinfo=UTC)),
        ("9 nov. 2026", None),
        ("Full-time", None),
        ("", None),
    ],
)
async def test_taleo_dates_in_either_format(
    http: httpx.AsyncClient,
    respx_mock: respx.MockRouter,
    text: str,
    expected: datetime | None,
) -> None:
    row = {"jobId": "7", "column": ["Analyst", '["Springfield"]', text], "locationsColumns": [1]}
    thr_site(respx_mock).respond(
        200, json={"requisitionList": [row], "pagingData": {"totalCount": 1}}
    )
    (job,) = await taleo.fetch_jobs(http, THR, search="analyst")

    assert job.posted_at == expected
    assert job.location == "Springfield"


async def test_taleo_copes_with_rows_it_does_not_expect(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    rows: list[object] = [
        {"jobId": "1", "column": ["Analyst"]},
        {
            "jobId": 2,
            "column": ["Springfield", "Buyer "],
            "linkedColumn": 1,
            "locationsColumns": [0],
        },
        {
            "jobId": "3",
            "column": ["Planner", "not json", "Nov 9, 2026"],
            "locationsColumns": [1, 9],
        },
        {
            "jobId": "4",
            "column": ["Clerk", '["US-Ohio-Akron","US-Ohio-Kent"]'],
            "locationsColumns": [1],
        },
        {"jobId": "5"},
        {"jobId": "6", "column": ["  "]},
        {"column": ["No id"]},
        {"jobId": "7", "column": None, "linkedColumn": None},
        "junk",
    ]
    # No total either: a short page is then the last one.
    route = thr_site(respx_mock).respond(200, json={"requisitionList": rows})
    found = await taleo.search_jobs(http, THR, search="analyst")

    assert [(j.job_id.rpartition(":")[2], j.title, j.location) for j in found.jobs] == [
        ("1", "Analyst", None),
        ("2", "Buyer", "Springfield"),
        ("3", "Planner", "not json"),
        ("4", "Clerk", "Akron, Ohio"),
    ]
    assert found.jobs[2].posted_at == datetime(2026, 11, 9, tzinfo=UTC)
    assert found.jobs[3].raw["locations"] == ["US-Ohio-Akron", "US-Ohio-Kent"]
    assert not found.capped
    assert len(route.calls) == 1

    route.respond(200, json=["not", "a", "listing"])
    with pytest.raises(ValueError, match="taleo"):
        await taleo.search_jobs(http, THR, search="analyst")


async def test_taleo_details_from_the_page_script(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    thr_site(respx_mock)
    taleo_site(respx_mock, TEXTRON_HOST, "textron", "textron-jobsearch.html")
    thr_detail = respx_mock.get(
        f"{THR_HOST}/careersection/ex3/jobdetail.ftl", params={"job": "709609", "lang": "en"}
    ).respond(200, html=taleo_page("thr-detail.html"))
    respx_mock.get(
        f"{TEXTRON_HOST}/careersection/textron/jobdetail.ftl",
        params={"job": "343159", "lang": "en"},
    ).respond(200, html=taleo_page("textron-detail.html"))

    thr = await with_description(http, taleo_job(THR, "709609"))
    assert thr_detail.calls
    assert thr.title == "Talent Management Systems Support Specialist - LMS"
    assert thr.description_text
    assert thr.description_text.startswith("Talent Management Systems Support Specialist")
    # The posting is split in two on the page: the role, then what it asks for.
    assert "What You Need" in thr.description_text
    assert "Bachelor's degree in education" in thr.description_text
    assert "%3C" not in thr.description_text
    assert "<p" not in thr.description_text
    assert thr.location == "Arlington"
    assert thr.posted_at == datetime(2026, 11, 9, 14, 11, 20, tzinfo=UTC)
    assert thr.raw["detail"]["jobschedule"] == "Full-time"

    # As captured: this tenant's page was read by contest number.
    textron = await taleo.fetch_details(http, taleo_job(TEXTRON, "1540407", contest_no="343159"))
    assert textron.job_id == f"{TEXTRON}:1540407"
    assert textron.title == "ATE Software Engineer II"
    assert textron.description_text
    assert "Who We Are" in textron.description_text
    assert "Qualifications" in textron.description_text
    assert textron.location == "Wilmington, Massachusetts"
    assert textron.posted_at == datetime(2026, 11, 4, 6, 26, 38, tzinfo=UTC)
    # Neither needs the section page: the address is in the slug.
    assert not any("jobsearch.ftl" in call.request.url.path for call in respx_mock.calls)


async def test_taleo_detail_without_the_script_falls_back_to_json_ld(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    thr_site(respx_mock)
    page = taleo_page("thr-detail.html").replace("api.fillList(", "api.other(")
    respx_mock.get(f"{THR_HOST}/careersection/ex3/jobdetail.ftl").respond(200, html=page)

    job = await taleo.fetch_details(http, taleo_job(THR, "709609", "Support Specialist"))

    assert job.title == "Support Specialist"
    assert job.description_text
    assert job.description_text.startswith("Talent Management Systems Support Specialist")
    assert job.posted_at == datetime(2026, 11, 9, tzinfo=UTC)

    respx_mock.get(f"{THR_HOST}/careersection/ex3/jobdetail.ftl").respond(
        200, html="<html><body><p>Something else</p></body></html>"
    )
    bare = taleo_job(THR, "709609")
    assert await taleo.fetch_details(http, bare) == bare


async def test_taleo_unknown_job_is_gone(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    # A job that's closed or never existed still answers 200, with a page saying so.
    taleo_site(respx_mock, TEXTRON_HOST, "textron", "textron-jobsearch.html")
    respx_mock.get(f"{TEXTRON_HOST}/careersection/textron/jobdetail.ftl").respond(
        200, html=taleo_page("textron-detail-unknown.html")
    )

    with pytest.raises(httpx.HTTPStatusError) as raised:
        await taleo.fetch_details(http, taleo_job(TEXTRON, "999999999"))
    assert raised.value.response.status_code == 404


def taleo_detail_numbers(route: respx.Route) -> list[str]:
    return [call.request.url.params["job"] for call in route.calls]


@pytest.mark.parametrize("listed", [True, False])
async def test_taleo_detail_unavailable_by_contest_number_is_read_by_id(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter, listed: bool
) -> None:
    thr_site(respx_mock)
    unavailable = taleo_page("textron-detail-unknown.html")
    detail = respx_mock.get(f"{THR_HOST}/careersection/ex3/jobdetail.ftl").mock(
        side_effect=lambda request: httpx.Response(
            200,
            html=taleo_page("thr-detail.html")
            if request.url.params["job"] == "709609"
            else unavailable,
        )
    )
    job = taleo_job(THR, "709609", contest_no="26012027")
    if listed:
        # As the search gives it: the address by id rides along. A job read back from the
        # database has only its id.
        by_id = f"{THR_HOST}/careersection/ex3/jobdetail.ftl?job=709609&lang=en"
        job = dataclasses.replace(job, other_urls=(by_id,))

    read = await taleo.fetch_details(http, job)

    assert taleo_detail_numbers(detail) == ["26012027", "709609"]
    assert read.title == "Talent Management Systems Support Specialist - LMS"
    assert read.description_text
    assert read.apply_url == job.apply_url


async def test_taleo_detail_unavailable_under_both_numbers_is_gone(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    thr_site(respx_mock)
    detail = respx_mock.get(f"{THR_HOST}/careersection/ex3/jobdetail.ftl").respond(
        200, html=taleo_page("textron-detail-unknown.html")
    )

    with pytest.raises(httpx.HTTPStatusError) as raised:
        await taleo.fetch_details(http, taleo_job(THR, "709609", contest_no="26012027"))
    assert raised.value.response.status_code == 404
    assert taleo_detail_numbers(detail) == ["26012027", "709609"]


async def test_taleo_detail_read_by_contest_number_asks_once(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    taleo_site(respx_mock, TEXTRON_HOST, "textron", "textron-jobsearch.html")
    detail = respx_mock.get(f"{TEXTRON_HOST}/careersection/textron/jobdetail.ftl").respond(
        200, html=taleo_page("textron-detail.html")
    )

    await taleo.fetch_details(http, taleo_job(TEXTRON, "1540407", contest_no="343159"))

    assert taleo_detail_numbers(detail) == ["343159"]


async def test_taleo_probe(http: httpx.AsyncClient, respx_mock: respx.MockRouter) -> None:
    thr_site(respx_mock)
    taleo_site(respx_mock, TEXTRON_HOST, "textron", "textron-jobsearch.html")
    taleo_site(respx_mock, "https://massanf.taleo.net", "ex", "massanf-jobsearch.html")

    assert await CLIENTS[AtsProvider.TALEO].probe(http, THR) == Board(
        AtsProvider.TALEO, THR, "Texas Health Resources"
    )
    # A site title is only a company name when it plainly is the tenant's: these two are
    # "Find a Career - Textron" and "MassCareers".
    assert await taleo.probe(http, TEXTRON) == Board(AtsProvider.TALEO, TEXTRON, None)
    assert await taleo.probe(http, "massanf|ex") == Board(AtsProvider.TALEO, "massanf|ex", None)
    assert not any(call.request.method == "POST" for call in respx_mock.calls)


def taleo_redirect(location: str) -> Callable[[httpx.Request], httpx.Response]:
    def reply(request: httpx.Request) -> httpx.Response:
        # As captured: the body of these redirects doesn't match its content-encoding, which
        # httpx can't read unless no encoding was asked for.
        if request.headers.get("accept-encoding") != "identity":
            raise httpx.DecodingError("Error -3 while decompressing data: incorrect header check")
        return httpx.Response(302, headers={"location": location})

    return reply


@pytest.mark.parametrize(
    ("slug", "location", "followed"),
    [
        # UnitedHealth Group sends its search to its own site, Kaiser to a sign-in.
        (
            "uhg|10000",
            "https://careers.unitedhealthgroup.com/search-jobs/",
            "https://careers.unitedhealthgroup.com/search-jobs/",
        ),
        (
            "kp|external",
            "/careersection/external/mysubmissions.ftl?lang=en",
            "https://kp.taleo.net/careersection/external/mysubmissions.ftl",
        ),
    ],
)
async def test_taleo_section_that_redirects_is_not_a_board(
    http: httpx.AsyncClient,
    respx_mock: respx.MockRouter,
    slug: str,
    location: str,
    followed: str,
) -> None:
    tenant, section = slug.split("|")
    host = f"https://{tenant}.taleo.net"
    respx_mock.get(f"{host}/robots.txt").respond(404, html=taleo_page("robots-404.html"))
    respx_mock.get(f"{host}/careersection/{section}/jobsearch.ftl").mock(
        side_effect=taleo_redirect(location)
    )
    search = respx_mock.post(f"{host}/careersection/rest/jobboard/searchjobs")
    elsewhere = respx_mock.get(url__startswith=followed)
    their_robots = respx_mock.get("https://careers.unitedhealthgroup.com/robots.txt")

    assert await taleo.probe(http, slug) is None
    with pytest.raises(BoardNotFound, match="taleo"):
        await taleo.fetch_jobs(http, slug, search="nurse")
    assert not search.calls
    assert not elsewhere.calls
    assert not their_robots.calls


async def test_taleo_section_page_without_a_portal_is_not_a_board(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    search = taleo_site(
        respx_mock, "https://kp.taleo.net", "external", "kp-jobsearch-redirected.html"
    )
    assert await taleo.probe(http, "kp|external") is None
    with pytest.raises(BoardNotFound):
        await taleo.fetch_jobs(http, "kp|external", search="nurse")

    respx_mock.get("https://acme.taleo.net/robots.txt").respond(404)
    respx_mock.get("https://acme.taleo.net/careersection/2/jobsearch.ftl").respond(404)
    assert await taleo.probe(http, "acme|2") is None
    with pytest.raises(BoardNotFound):
        await taleo.fetch_jobs(http, "acme|2", search="nurse")
    assert not search.calls


async def test_taleo_follows_a_redirect_that_stays_on_the_section_page(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    respx_mock.get(f"{THR_HOST}/robots.txt").respond(404)
    page = respx_mock.get(f"{THR_HOST}/careersection/ex3/jobsearch.ftl").mock(
        side_effect=[
            httpx.Response(302, headers={"location": "/careersection/ex3/jobsearch.ftl?lang=en"}),
            httpx.Response(200, html=taleo_page("thr-jobsearch.html")),
        ]
    )
    assert await taleo.probe(http, THR) is not None
    assert len(page.calls) == 2


async def test_taleo_hands_back_a_redirect_to_a_blocked_platform(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    respx_mock.get(f"{THR_HOST}/robots.txt").respond(404)
    page = respx_mock.get(f"{THR_HOST}/careersection/ex3/jobsearch.ftl").respond(
        302, headers={"location": "https://www.linkedin.com/jobs/view/1"}
    )

    # A hop to another host is never taken, so this one is never refused either.
    response = await taleo.Site(http, THR).get("/careersection/ex3/jobsearch.ftl")
    assert response.status_code == 302
    assert response.headers["location"] == "https://www.linkedin.com/jobs/view/1"
    assert await taleo.probe(http, THR) is None
    assert len(page.calls) == 2


async def test_taleo_gives_up_on_a_redirect_loop(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    respx_mock.get(f"{THR_HOST}/robots.txt").respond(404)
    page = respx_mock.get(f"{THR_HOST}/careersection/ex3/jobsearch.ftl").respond(
        302, headers={"location": "/careersection/ex3/jobsearch.ftl?lang=en"}
    )

    with pytest.raises(RefusedHost) as raised:
        await taleo.probe(http, THR)
    assert str(raised.value) == "refusing to contact texashealth.taleo.net: too many redirects"
    # The first request and five hops.
    assert len(page.calls) == 6


async def test_taleo_respects_robots(http: httpx.AsyncClient, respx_mock: respx.MockRouter) -> None:
    respx_mock.get(f"{THR_HOST}/robots.txt").respond(
        200, text="User-agent: *\nDisallow: /careersection/rest/\n"
    )
    respx_mock.get(f"{THR_HOST}/careersection/ex3/jobsearch.ftl").respond(
        200, html=taleo_page("thr-jobsearch.html")
    )
    search = respx_mock.post(f"{THR_HOST}/careersection/rest/jobboard/searchjobs")

    with pytest.raises(RefusedHost, match="robots"):
        await taleo.fetch_jobs(http, THR, search="nurse")
    assert not search.calls

    respx_mock.get(f"{TEXTRON_HOST}/robots.txt").respond(200, text="User-agent: *\nDisallow: /\n")
    section = respx_mock.get(f"{TEXTRON_HOST}/careersection/textron/jobsearch.ftl")
    with pytest.raises(RefusedHost, match="robots"):
        await taleo.probe(http, TEXTRON)
    assert not section.calls


@pytest.mark.parametrize(
    "slug",
    [
        "",
        "texashealth",
        "texashealth/ex3",
        "texashealth|",
        "|ex3",
        "texashealth|ex3|12100020897",
        "texashealth.taleo.net|ex3",
        "texashealth|rest",
        "texashealth|iam",
        "texashealth|2026PRD.1.5.11.3.0",
        "texashealth|ex3/jobsearch.ftl",
        "tbe|chp01",
        "www|ex3",
    ],
)
async def test_taleo_rejects_slugs_that_are_not_a_career_section(
    http: httpx.AsyncClient, slug: str
) -> None:
    with pytest.raises(ValueError, match="taleo"):
        await taleo.fetch_jobs(http, slug)


async def test_taleo_is_searched_not_listed_whole(http: httpx.AsyncClient) -> None:
    assert AtsProvider.TALEO in SEARCHED
    with pytest.raises(ValueError, match="listed whole"):
        await fetch_board(http, AtsProvider.TALEO, THR)


async def test_taleo_reads_a_third_tenants_rows(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    route = taleo_site(respx_mock, "https://massanf.taleo.net", "ex", "massanf-jobsearch.html")
    route.mock(return_value=taleo_results("massanf-search-software-engineer.json"))
    jobs = await taleo.fetch_jobs(http, "massanf|ex", search="software engineer")

    assert [job.title for job in jobs] == [
        "Senior AI Engineer",
        "Innovation Assistant Director",
        "Network Engineer",
    ]
    first = jobs[0]
    assert first.job_id == "massanf|ex:1094553"
    # Region then city can't be told from a hyphenated city, so it's kept as written.
    assert first.location == "Massachusetts-Boston"
    assert first.posted_at == datetime(2026, 10, 29, tzinfo=UTC)
    assert first.raw["contest_no"] == "260007JK"
    assert first.apply_url == (
        "https://massanf.taleo.net/careersection/ex/jobdetail.ftl?job=260007JK&lang=en"
    )
    assert route.calls.last.request.url.params["portal"] == "101430233"

    route.mock(return_value=taleo_results("massanf-search-title-analyst.json"))
    analysts = await taleo.search_jobs(http, "massanf|ex", search="analyst")
    assert len(analysts.jobs) == 25
    assert not analysts.capped


async def test_taleo_apply_page_links_to_its_own_job_not_the_first_row(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    # Every job in a section shares one path; only the query says which it is.
    taleo_site(respx_mock, TEXTRON_HOST, "textron", "textron-jobsearch.html").mock(
        return_value=taleo_results("textron-search-software-engineer.json", total=25)
    )
    jobs = await taleo.fetch_jobs(http, TEXTRON, search="software engineer")
    page = f"{TEXTRON_HOST}/careersection/textron/jobdetail.ftl"

    for number in ("343159", "1540407"):
        seen = posting(
            company_name="Textron",
            title="Engineer",
            location=None,
            apply_url=f"{page}?job={number}",
        )
        found = resolve(seen, jobs)
        assert found.job is not None
        assert (found.job.job_id, found.job.title) == (
            f"{TEXTRON}:1540407",
            "ATE Software Engineer II",
        )
        assert found.reasons == ("same apply URL",)

    gone = posting(
        company_name="Textron", title="Zookeeper", location=None, apply_url=f"{page}?job=999999999"
    )
    assert resolve(gone, jobs).job is None


CHUBB_HOST = "https://fa-ewgu-saasfaprod1.fa.ocs.oraclecloud.com"
CHUBB = "fa-ewgu-saasfaprod1.fa.ocs.oraclecloud.com|CX_2001"
SINAI_HOST = "https://ejis.fa.us6.oraclecloud.com"
SINAI = "ejis.fa.us6.oraclecloud.com|CX"
UWH_HOST = "https://eimy.fa.us6.oraclecloud.com"
UWH = "eimy.fa.us6.oraclecloud.com|CX_1"
ORACLE_SEARCH = "/hcmRestApi/resources/latest/recruitingCEJobRequisitions"
ORACLE_DETAIL = "/hcmRestApi/resources/latest/recruitingCEJobRequisitionDetails"
ORACLE_SITES = "/hcmUI/CandidateExperience/en/sites"


def oracle_site(respx_mock: respx.MockRouter, host: str) -> respx.Route:
    respx_mock.get(f"{host}/robots.txt").respond(404, html=oracle_page("robots-404.html"))
    return respx_mock.get(f"{host}{ORACLE_SEARCH}")


def oracle_job(slug: str, job_id: str, title: str = "Analyst") -> AtsJob:
    host, site = slug.split("|")
    return AtsJob(
        provider=AtsProvider.ORACLE,
        slug=slug,
        job_id=f"{slug}:{job_id}",
        title=title,
        location=None,
        workplace=Workplace.UNKNOWN,
        description_text=None,
        apply_url=f"https://{host}{ORACLE_SITES}/{site}/job/{job_id}",
        posted_at=datetime(2026, 9, 4, tzinfo=UTC),
    )


async def test_oracle_fetch_jobs_maps_fixture(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    oracle_site(respx_mock, CHUBB_HOST).respond(
        200, json=fixture("oracle/chubb-search-software-engineer.json")
    )
    jobs = await fetch_jobs(http, AtsProvider.ORACLE, CHUBB, search="software engineer")

    assert len(jobs) == 25
    by_id = {job.job_id.rpartition(":")[2]: job for job in jobs}
    london = by_id["38488"]
    assert london.provider is AtsProvider.ORACLE
    assert london.slug == CHUBB
    assert london.job_id == f"{CHUBB}:38488"
    assert london.title == (
        "Senior FinOps Manager, Global IT Platforms and Global IT Infrastructure"
    )
    # Only the home country is dropped from a place.
    assert london.location == "London, United Kingdom"
    assert london.workplace is Workplace.UNKNOWN
    assert london.posted_at == datetime(2026, 11, 10, tzinfo=UTC)
    assert london.description_text is None
    assert london.apply_url == f"{CHUBB_HOST}{ORACLE_SITES}/CX_2001/job/38488"
    assert london.raw["country"] == "GB"
    places = {job.location for job in jobs}
    assert "Jersey City, NJ" in places
    assert not any(place and place.endswith(", United States") for place in places)


async def test_oracle_reads_another_tenants_workplace_and_places(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    oracle_site(respx_mock, UWH_HOST).respond(
        200, json=fixture("oracle/uwhealth-search-analyst.json")
    )
    jobs = await oracle.fetch_jobs(http, UWH, search="analyst")

    assert [(job.title, job.location, job.workplace) for job in jobs] == [
        ("Clinical Registry Analyst", "Madison, WI", Workplace.REMOTE),
        ("Coding Quality Analyst", "Madison, WI", Workplace.REMOTE),
        ("Corporate Strategy Planning Analyst", "WI", Workplace.REMOTE),
        ("Pricing Analyst", "Middleton, WI", Workplace.HYBRID),
        ("Coding Quality Analyst - Inpatient", "Middleton, WI", Workplace.REMOTE),
    ]
    pricing = jobs[3]
    assert pricing.job_id == f"{UWH}:51475"
    assert pricing.posted_at == datetime(2026, 9, 4, tzinfo=UTC)
    assert pricing.apply_url == f"{UWH_HOST}{ORACLE_SITES}/CX_1/job/51475"
    assert pricing.raw["secondary_locations"] == ["United States"]
    assert pricing.raw["short_description"].startswith("This is a hybrid position")

    # Mount Sinai gives every job the country and nothing else.
    oracle_site(respx_mock, SINAI_HOST).respond(
        200, json=fixture("oracle/sinai-search-software-engineer.json")
    )
    sinai = await oracle.fetch_jobs(http, SINAI, search="software engineer")
    assert len(sinai) == 12
    assert {job.location for job in sinai} == {"United States"}


async def test_oracle_search_param_sent(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    route = oracle_site(respx_mock, CHUBB_HOST).respond(
        200, json=fixture("oracle/chubb-search-noresults.json")
    )
    await oracle.fetch_jobs(http, CHUBB, search='Software "Engineer", Backend (Python)')
    await oracle.fetch_jobs(http, CHUBB)

    # The finder's own punctuation goes as it is; the keyword's is quoted and encoded.
    assert [call.request.url.query.decode() for call in route.calls] == [
        "onlyData=true&expand=requisitionList.secondaryLocations&finder=findReqs;"
        "siteNumber=CX_2001,keyword=%22Software%20Engineer%2C%20Backend%22,limit=25,offset=0,"
        "sortBy=POSTING_DATES_DESC",
        "onlyData=true&expand=requisitionList.secondaryLocations&finder=findReqs;"
        "siteNumber=CX_2001,limit=25,offset=0,sortBy=POSTING_DATES_DESC",
    ]


def oracle_offsets(route: respx.Route) -> list[str]:
    return [re.findall(r"offset=(\d+)", call.request.url.query.decode())[0] for call in route.calls]


async def test_oracle_pagination(http: httpx.AsyncClient, respx_mock: respx.MockRouter) -> None:
    route = oracle_site(respx_mock, CHUBB_HOST).mock(
        side_effect=[
            httpx.Response(200, json=fixture(f"oracle/chubb-search-{name}.json"))
            for name in ("software-engineer", "software-engineer-page2", "beyond-end")
        ]
    )
    found = await oracle.search_jobs(http, CHUBB, search="software engineer")

    assert oracle_offsets(route) == ["0", "25", "50"]
    assert len({job.job_id for job in found.jobs}) == 50
    assert not found.capped
    paths = [call.request.url.path for call in respx_mock.calls]
    assert paths.count("/robots.txt") == 1


async def test_oracle_stops_at_the_total(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    route = oracle_site(respx_mock, SINAI_HOST).respond(
        200, json=fixture("oracle/sinai-search-software-engineer.json")
    )
    found = await oracle.search_jobs(http, SINAI, search="software engineer")
    assert (len(route.calls), len(found.jobs), found.capped) == (1, 12, False)

    # Without a count, a short page is the last and a full one isn't.
    for name, calls in (("sinai-search-software-engineer.json", 1), ("sinai-search-nurse.json", 4)):
        data = fixture(f"oracle/{name}")
        del data["items"][0]["TotalJobsCount"]
        route.respond(200, json=data)
        before = len(route.calls)
        await oracle.search_jobs(http, SINAI, search="nurse")
        assert len(route.calls) - before == calls


async def test_oracle_pagination_stops_at_max_pages(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    # 525 matches, 25 a page.
    route = oracle_site(respx_mock, SINAI_HOST).respond(
        200, json=fixture("oracle/sinai-search-nurse.json")
    )
    found = await oracle.search_jobs(http, SINAI, search="nurse")

    assert oracle_offsets(route) == ["0", "25", "50", "75"]
    assert len(route.calls) == oracle.MAX_PAGES
    assert len(found.jobs) == 25
    assert found.capped


@pytest.mark.parametrize("name", ["chubb-search-noresults.json", "chubb-search-bad-site.json"])
async def test_oracle_no_results(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter, name: str
) -> None:
    # A site number the tenant doesn't have answers with no job list at all.
    route = oracle_site(respx_mock, CHUBB_HOST).respond(200, json=fixture(f"oracle/{name}"))
    found = await oracle.search_jobs(http, CHUBB, search="Zzqxqnonexistent")

    assert found.jobs == []
    assert not found.capped
    assert len(route.calls) == 1


async def test_oracle_copes_with_rows_it_does_not_expect(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    data = fixture("oracle/uwhealth-search-analyst.json")
    rows = data["items"][0]["requisitionList"]
    rows[0]["Id"] = None
    rows[1]["Title"] = ""
    rows[2] = "nonsense"
    rows[3] |= {"PostedDate": "soon", "PrimaryLocation": None, "secondaryLocations": None}
    route = oracle_site(respx_mock, UWH_HOST).respond(200, json=data)

    found = await oracle.search_jobs(http, UWH, search="analyst")
    assert [job.title for job in found.jobs] == [
        "Pricing Analyst",
        "Coding Quality Analyst - Inpatient",
    ]
    assert (found.jobs[0].posted_at, found.jobs[0].location) == (None, None)
    assert found.jobs[0].raw["secondary_locations"] == []

    for body in ([], {"items": []}, {"items": ["nonsense"]}, {"count": 1}):
        route.respond(200, json=body)
        with pytest.raises(ValueError, match="oracle"):
            await oracle.search_jobs(http, UWH, search="analyst")


async def test_oracle_details(http: httpx.AsyncClient, respx_mock: respx.MockRouter) -> None:
    oracle_site(respx_mock, CHUBB_HOST)
    oracle_site(respx_mock, UWH_HOST)
    chubb_route = respx_mock.get(f"{CHUBB_HOST}{ORACLE_DETAIL}").respond(
        200, json=fixture("oracle/chubb-detail.json")
    )
    respx_mock.get(f"{UWH_HOST}{ORACLE_DETAIL}").respond(
        200, json=fixture("oracle/uwhealth-detail.json")
    )

    chubb = await with_description(http, oracle_job(CHUBB, "37371"))
    assert chubb_route.calls.last.request.url.query.decode() == (
        "expand=all&onlyData=true&finder=ById;Id=%2237371%22,siteNumber=CX_2001"
    )
    assert chubb.title == "Sr. Software Engineer"
    assert chubb.location == "Whitehouse Station, NJ"
    assert chubb.workplace is Workplace.UNKNOWN
    assert chubb.posted_at == datetime(2026, 10, 31, 4, tzinfo=UTC)
    assert chubb.description_text is not None
    assert chubb.description_text.startswith(
        "As a Senior Software Engineer in Major Accounts Technology"
    )
    # The qualifications follow the description; the employer's boilerplate is left out.
    assert "- 8+ years of professional experience in software engineering" in (
        chubb.description_text
    )
    assert "Chubb is a world leader in insurance" not in chubb.description_text
    assert chubb.raw["detail"] == {
        "category": "Software Engineering",
        "job_schedule": "Full time",
        "contract_type": "Regular",
        "job_function": "Engineering",
        "legal_employer": "ACE American Insurance Company",
        "flex_fields": {},
    }

    uwh = await oracle.fetch_details(http, oracle_job(UWH, "51475"))
    assert uwh.title == "Pricing Analyst"
    assert uwh.location == "Middleton, WI"
    assert uwh.workplace is Workplace.HYBRID
    # The detail has no posting date, so the row's stays.
    assert uwh.posted_at == datetime(2026, 9, 4, tzinfo=UTC)
    assert uwh.description_text is not None
    assert uwh.description_text.startswith("This is a hybrid position for individuals living")
    assert uwh.raw["detail"]["flex_fields"] == {"FTE": "1", "Pay Range": "$73,930 - $110,896"}


async def test_oracle_unknown_job_is_gone(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    # A job that's closed or never existed still answers 200, with no items.
    oracle_site(respx_mock, CHUBB_HOST)
    respx_mock.get(f"{CHUBB_HOST}{ORACLE_DETAIL}").respond(
        200, json=fixture("oracle/chubb-detail-unknown.json")
    )

    with pytest.raises(httpx.HTTPStatusError) as raised:
        await oracle.fetch_details(http, oracle_job(CHUBB, "999999999"))
    assert raised.value.response.status_code == 404


async def test_oracle_probe(http: httpx.AsyncClient, respx_mock: respx.MockRouter) -> None:
    for host, site, page in (
        (CHUBB_HOST, "CX_2001", "chubb-site.html"),
        (SINAI_HOST, "CX", "sinai-site.html"),
        (UWH_HOST, "CX_1", "uwhealth-site.html"),
    ):
        oracle_site(respx_mock, host)
        respx_mock.get(f"{host}{ORACLE_SITES}/{site}").respond(200, html=oracle_page(page))

    assert await CLIENTS[AtsProvider.ORACLE].probe(http, CHUBB) == Board(
        AtsProvider.ORACLE, CHUBB, "Chubb"
    )
    assert await oracle.probe(http, UWH) == Board(AtsProvider.ORACLE, UWH, "UW Health")
    # Mount Sinai never named its site, which then carries Oracle's default name.
    assert await oracle.probe(http, SINAI) == Board(AtsProvider.ORACLE, SINAI, None)
    assert not any(ORACLE_SEARCH in call.request.url.path for call in respx_mock.calls)


@pytest.mark.parametrize(
    ("site_name", "company"),
    [
        ("Chubb External", "Chubb"),
        ("Chubb Externe", "Chubb"),
        ("Acme External Careers", "Acme"),
        ("Acme - Careers", "Acme"),
        ("ACME JOBS", "ACME"),
        ("Acme Careers Europe", "Acme Careers Europe"),
        ("External Affairs Group", "External Affairs Group"),
        ("Jobsite", "Jobsite"),
        ("Careers", None),
        ("External Careers", None),
        ("Acme: Careers", "Acme"),
        ("Acme | Jobs", "Acme"),
        ("Acme (External)", "Acme"),
        ("Acme (External Careers)", "Acme"),
        ("Acme, Inc. Careers", "Acme, Inc."),
        ("Acme (US)", "Acme (US)"),
        ("Careers at Acme", "Acme"),
        ("Jobs at Acme External", "Acme"),
        ("At Home Careers", "At Home"),
        ("Careers at", None),
        ("(Careers)", None),
        ("Acme Internal", "Acme"),
        ("Acme Karriere", "Acme"),
        ("Acme Carrières", "Acme"),
        ("Acme Carrie\u0300res", "Acme"),
        ("Acme Carrieres", "Acme"),
        ("Career @ Acme", "Acme"),
        ("Acme [External]", "Acme"),
        ("Acme (Global Careers)", "Acme (Global Careers)"),
        ("Acme [US Jobs]", "Acme [US Jobs]"),
        ("Acme (Campus & Internal)", "Acme (Campus & Internal)"),
    ],
)
async def test_oracle_site_named_for_its_audience_gives_the_company(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter, site_name: str, company: str | None
) -> None:
    oracle_site(respx_mock, CHUBB_HOST)
    page = oracle_page("chubb-site.html")
    assert 'og:site_name" content="Chubb External"' in page
    page = page.replace(
        'og:site_name" content="Chubb External"', f'og:site_name" content="{site_name}"'
    )
    respx_mock.get(f"{CHUBB_HOST}{ORACLE_SITES}/CX_2001").respond(200, html=page)

    assert await oracle.probe(http, CHUBB) == Board(AtsProvider.ORACLE, CHUBB, company)


async def test_oracle_site_the_tenant_does_not_have_is_not_a_board(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    oracle_site(respx_mock, CHUBB_HOST)
    slug = CHUBB.replace("CX_2001", "CX_9999")
    # An unknown site number is sent to the tenant's default site.
    unknown = respx_mock.get(f"{CHUBB_HOST}{ORACLE_SITES}/CX_9999").respond(
        302, headers={"location": f"{CHUBB_HOST}{ORACLE_SITES}/CX_2001"}
    )
    default = respx_mock.get(f"{CHUBB_HOST}{ORACLE_SITES}/CX_2001").respond(
        200, html=oracle_page("chubb-site.html")
    )
    assert await oracle.probe(http, slug) is None
    assert len(unknown.calls) == 1
    assert not default.calls

    # A page that answers for another site of the tenant is that site's board.
    unknown.respond(200, html=oracle_page("chubb-site.html"))
    assert await oracle.probe(http, slug) == Board(AtsProvider.ORACLE, CHUBB, "Chubb")
    # A page that answers for a site on another pod isn't this one.
    unknown.respond(200, html=oracle_page("uwhealth-site.html"))
    assert await oracle.probe(http, slug) is None
    for status in (404, 410):
        unknown.respond(status)
        assert await oracle.probe(http, slug) is None


ORACLE_OWN_HOST = "https://eeho.fa.us2.oraclecloud.com"
ORACLE_OWN = "eeho.fa.us2.oraclecloud.com|CX_45001"


async def test_oracle_site_asked_for_by_name_is_the_board_under_its_number(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    oracle_site(respx_mock, ORACLE_OWN_HOST)
    by_name = respx_mock.get(f"{ORACLE_OWN_HOST}{ORACLE_SITES}/jobsearch").respond(
        200, html=oracle_page("oracle-site-by-name.html")
    )
    slug = ORACLE_OWN.replace("CX_45001", "jobsearch")

    assert await oracle.probe(http, slug) == Board(AtsProvider.ORACLE, ORACLE_OWN, "Oracle")
    assert await Visits(http).probe(AtsProvider.ORACLE, slug) == Board(
        AtsProvider.ORACLE, ORACLE_OWN, "Oracle"
    )

    # The number alone, with no pod beside it, could be any tenant's.
    page = oracle_page("oracle-site-by-name.html")
    by_name.respond(200, html=page.replace("data-apibaseurl", "data-other"))
    assert await oracle.probe(http, slug) is None
    by_name.respond(200, html=page.replace("eeho.fa.us2", "abcd.fa.us6"))
    assert await oracle.probe(http, slug) is None


async def test_oracle_site_without_english_is_read_in_its_own_language(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    oracle_site(respx_mock, CHUBB_HOST)
    french = ORACLE_SITES.replace("/en/", "/fr/")
    # A language the site doesn't have is sent to the same site in the one it does.
    english = respx_mock.get(f"{CHUBB_HOST}{ORACLE_SITES}/CX_2001").respond(
        302, headers={"location": f"{CHUBB_HOST}{french}/CX_2001"}
    )
    own = respx_mock.get(f"{CHUBB_HOST}{french}/CX_2001").respond(
        200, html=oracle_page("chubb-site-fr.html")
    )

    assert await oracle.probe(http, CHUBB) == Board(AtsProvider.ORACLE, CHUBB, "Chubb")
    assert len(english.calls) == 1
    assert len(own.calls) == 1


async def test_oracle_other_site_in_another_language_is_not_a_board(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    oracle_site(respx_mock, CHUBB_HOST)
    french = ORACLE_SITES.replace("/en/", "/fr/")
    slug = CHUBB.replace("CX_2001", "CX_9999")
    unknown = respx_mock.get(f"{CHUBB_HOST}{ORACLE_SITES}/CX_9999")
    default = respx_mock.get(f"{CHUBB_HOST}{french}/CX_2001").respond(
        200, html=oracle_page("chubb-site-fr.html")
    )
    job = respx_mock.get(f"{CHUBB_HOST}{french}/CX_9999/job/1").respond(200, html="")
    for location in (f"{french}/CX_2001", f"{french}/CX_9999/job/1", "/hcmUI/fr/sites/CX_9999"):
        unknown.respond(302, headers={"location": location})
        assert await oracle.probe(http, slug) is None
    assert not default.calls
    assert not job.calls


async def test_oracle_follows_a_language_with_a_region(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    oracle_site(respx_mock, CHUBB_HOST)
    english = respx_mock.get(f"{CHUBB_HOST}{ORACLE_SITES}/CX_2001")
    for language in ("fr-CA", "zh-Hans-CN", "fil"):
        address = f"{CHUBB_HOST}{ORACLE_SITES.replace('/en/', f'/{language}/')}/CX_2001"
        own = respx_mock.get(address).respond(200, html=oracle_page("chubb-site-fr.html"))
        english.respond(302, headers={"location": address})
        assert await oracle.probe(http, CHUBB) == Board(AtsProvider.ORACLE, CHUBB, "Chubb")
        assert len(own.calls) == 1


async def test_oracle_same_site_under_something_that_is_no_language_is_not_a_board(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    oracle_site(respx_mock, CHUBB_HOST)
    english = respx_mock.get(f"{CHUBB_HOST}{ORACLE_SITES}/CX_2001")
    for part in ("preview", "e2", "fr_CA", "fr-", "12"):
        address = f"{CHUBB_HOST}{ORACLE_SITES.replace('/en/', f'/{part}/')}/CX_2001"
        other = respx_mock.get(address).respond(200, html=oracle_page("chubb-site.html"))
        english.respond(302, headers={"location": address})
        assert await oracle.probe(http, CHUBB) is None
        assert not other.calls


async def test_oracle_languages_that_send_to_each_other_are_not_a_board(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    oracle_site(respx_mock, CHUBB_HOST)
    french = ORACLE_SITES.replace("/en/", "/fr/")
    english = respx_mock.get(f"{CHUBB_HOST}{ORACLE_SITES}/CX_2001").respond(
        302, headers={"location": f"{french}/CX_2001"}
    )
    own = respx_mock.get(f"{CHUBB_HOST}{french}/CX_2001")

    # Only the English address was ours to ask for: where the other language sends is not read.
    for back in (f"{ORACLE_SITES}/CX_2001", f"{ORACLE_SITES.replace('/en/', '/de/')}/CX_2001"):
        own.respond(302, headers={"location": back})
        assert await oracle.probe(http, CHUBB) is None
    assert len(english.calls) == 2
    assert len(own.calls) == 2


async def test_oracle_hands_back_a_redirect_to_a_blocked_platform(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    oracle_site(respx_mock, CHUBB_HOST)
    page = respx_mock.get(f"{CHUBB_HOST}{ORACLE_SITES}/CX_2001").respond(
        302, headers={"location": "https://www.linkedin.com/jobs/view/1"}
    )

    # A hop to another host is never taken, so this one is never refused either.
    response = await oracle.Site(http, CHUBB).get(f"{ORACLE_SITES}/CX_2001")
    assert response.status_code == 302
    assert response.headers["location"] == "https://www.linkedin.com/jobs/view/1"
    assert await oracle.probe(http, CHUBB) is None
    assert len(page.calls) == 2


async def test_oracle_gives_up_on_a_redirect_loop(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    oracle_site(respx_mock, CHUBB_HOST)
    page = respx_mock.get(f"{CHUBB_HOST}{ORACLE_SITES}/CX_2001").respond(
        302, headers={"location": f"{ORACLE_SITES}/CX_2001?lang=en"}
    )

    with pytest.raises(RefusedHost) as raised:
        await oracle.probe(http, CHUBB)
    assert str(raised.value) == (
        "refusing to contact fa-ewgu-saasfaprod1.fa.ocs.oraclecloud.com: too many redirects"
    )
    assert len(page.calls) == 6


async def test_oracle_respects_robots(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    respx_mock.get(f"{CHUBB_HOST}/robots.txt").respond(
        200, text="User-agent: *\nDisallow: /hcmRestApi/\n"
    )
    search = respx_mock.get(f"{CHUBB_HOST}{ORACLE_SEARCH}")
    detail = respx_mock.get(f"{CHUBB_HOST}{ORACLE_DETAIL}")

    with pytest.raises(RefusedHost, match="robots"):
        await oracle.fetch_jobs(http, CHUBB, search="nurse")
    with pytest.raises(RefusedHost, match="robots"):
        await oracle.fetch_details(http, oracle_job(CHUBB, "37371"))
    assert not search.calls
    assert not detail.calls

    respx_mock.get(f"{SINAI_HOST}/robots.txt").respond(200, text="User-agent: *\nDisallow: /\n")
    page = respx_mock.get(f"{SINAI_HOST}{ORACLE_SITES}/CX")
    with pytest.raises(RefusedHost, match="robots"):
        await oracle.probe(http, SINAI)
    assert not page.calls


def test_oracle_slugs() -> None:
    assert oracle.slug_for("FA-EWGU-SaasFaProd1.fa.ocs.OracleCloud.com", "CX_2001") == CHUBB
    assert oracle.parse_slug(SINAI) == ("ejis.fa.us6.oraclecloud.com", "CX")
    # The site number keeps its case.
    assert oracle.slug_for("ejis.fa.us6.oraclecloud.com", "cx_1") == (
        "ejis.fa.us6.oraclecloud.com|cx_1"
    )


@pytest.mark.parametrize(
    "slug",
    [
        "",
        "ejis.fa.us6.oraclecloud.com",
        "ejis.fa.us6.oraclecloud.com|",
        "|CX",
        "ejis.fa.us6.oraclecloud.com/CX",
        "ejis.fa.us6.oraclecloud.com|CX|1",
        "ejis.fa.us6.oraclecloud.com|CX/job/1",
        "ejis.fa.us6.oraclecloud.com|CX-1",
        "ejis.fa.us6.oraclecloud.com|CX 1",
        f"ejis.fa.us6.oraclecloud.com|{'C' * 33}",
        "EJIS.fa.us6.oraclecloud.com|CX",
        "oraclecloud.com|CX",
        "evil.com|CX",
        "ejis.fa.us6.oraclecloud.com.evil.com|CX",
        "evil.com/x.oraclecloud.com|CX",
        "ejis.fa.us6.oraclecloud.com:8443|CX",
        "user@ejis.fa.us6.oraclecloud.com|CX",
        "ejis..oraclecloud.com|CX",
        "-ejis.fa.us6.oraclecloud.com|CX",
        "ejis\n.fa.us6.oraclecloud.com|CX",
    ],
)
async def test_oracle_rejects_slugs_that_are_not_a_career_site(
    http: httpx.AsyncClient, slug: str
) -> None:
    with pytest.raises(ValueError, match="oracle"):
        await oracle.fetch_jobs(http, slug)
    with pytest.raises(ValueError, match="oracle"):
        oracle.Site(http, slug)


async def test_oracle_is_searched_not_listed_whole(http: httpx.AsyncClient) -> None:
    client = CLIENTS[AtsProvider.ORACLE]
    assert AtsProvider.ORACLE in SEARCHED
    assert client.poll is not None
    assert client.visit is not None
    assert client.details is not None
    assert not client.guessed
    assert client.search_domains == ("oraclecloud.com",)
    assert list(CLIENTS)[-1] is AtsProvider.ORACLE
    with pytest.raises(ValueError, match="listed whole"):
        await fetch_board(http, AtsProvider.ORACLE, CHUBB)


async def test_oracle_job_page_address_matches_its_job(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    oracle_site(respx_mock, CHUBB_HOST).respond(
        200, json=fixture("oracle/chubb-search-software-engineer.json")
    )
    jobs = await oracle.fetch_jobs(http, CHUBB, search="software engineer")

    seen = posting(
        company_name="Chubb",
        title="Engineer",
        location=None,
        apply_url=f"{CHUBB_HOST}{ORACLE_SITES}/CX_2001/job/38478/?utm_medium=jobshare",
    )
    found = resolve(seen, jobs)
    assert found.job is not None
    assert (found.job.job_id, found.job.title) == (f"{CHUBB}:38478", "Java Software Engineer")
    assert found.reasons == ("same apply URL",)
