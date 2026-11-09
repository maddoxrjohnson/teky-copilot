import json
from datetime import UTC, datetime

import httpx
import pytest
import respx

from teky.ats import (
    Board,
    fetch_jobs,
    greenhouse,
    html_to_text,
    lever,
    smartrecruiters,
    with_description,
    workday,
)
from teky.domain.enums import AtsProvider, Workplace
from tests.ats.conftest import fixture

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
