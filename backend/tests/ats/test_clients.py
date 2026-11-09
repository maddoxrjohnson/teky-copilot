import json
import re
from datetime import UTC, datetime

import httpx
import pytest
import respx

from teky.ats import (
    Board,
    fetch_jobs,
    greenhouse,
    html_to_text,
    icims,
    lever,
    smartrecruiters,
    successfactors,
    with_description,
    workday,
)
from teky.ats.clients import PROBES, fetch_board
from teky.ats.resolver import resolve
from teky.domain.enums import AtsProvider, Workplace
from teky.http import RefusedHost
from tests.ats.conftest import FIXTURES, fixture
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


def icims_page(name: str) -> str:
    return (FIXTURES / "icims" / name).read_text()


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


@pytest.mark.parametrize("provider", [AtsProvider.TALEO, AtsProvider.ORACLE])
async def test_providers_without_a_client_cannot_be_listed(
    http: httpx.AsyncClient, provider: AtsProvider
) -> None:
    with pytest.raises(ValueError, match="no client"):
        await fetch_jobs(http, provider, "acme")
    with pytest.raises(ValueError, match="listed whole"):
        await fetch_board(http, provider, "acme")
    assert provider not in PROBES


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


def sf_page(name: str) -> str:
    return (FIXTURES / "successfactors" / name).read_text()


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

    assert await PROBES[AtsProvider.SUCCESSFACTORS](http, ORNL) == Board(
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
