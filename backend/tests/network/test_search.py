import httpx
import respx

from teky.network.brave import BRAVE_URL
from teky.network.search import (
    from_web_search,
    parse_result,
    result_urls,
    search_queries,
)
from tests.fakes import a_budget


def result(title: str, url: str, description: str = "") -> dict[str, str]:
    return {"title": title, "url": url, "description": description}


def test_queries_cover_recruiters_the_team_and_alumni() -> None:
    assert search_queries("Acme", team="Perception", school="Northfield State University") == [
        '"Acme" recruiter',
        '"Acme" university recruiter',
        '"Acme" Perception engineering manager',
        '"Acme" "Northfield State University"',
    ]
    assert len(search_queries("Acme")) == 2


def test_linkedin_results_are_data_only() -> None:
    cand = parse_result(
        result(
            "Marcus O'Neil - University Recruiter - Acme Robotics | LinkedIn",
            "https://www.linkedin.com/in/marcusoneil-example?trk=x",
            "Experience: Acme Robotics · Education: Northfield State University · "
            "Location: Pittsburgh",
        ),
        "Acme Robotics",
        "Northfield State University",
    )
    assert cand is not None
    assert cand.full_name == "Marcus O'Neil"
    assert cand.title == "University Recruiter"
    assert cand.linkedin_url == "https://www.linkedin.com/in/marcusoneil-example"
    assert cand.alumni


def test_title_at_company() -> None:
    cand = parse_result(
        result(
            "Jane Doe - VP of Engineering at Acme | The Org", "https://theorg.example/acme/jane"
        ),
        "Acme",
        None,
    )
    assert cand is not None
    assert (cand.title, cand.linkedin_url, cand.alumni) == ("VP of Engineering", None, False)


def test_results_about_other_companies_are_dropped() -> None:
    assert (
        parse_result(
            result(
                "Jane Doe - Recruiter - Acme Games | LinkedIn", "https://linkedin.com/in/jd-example"
            ),
            "Acme Robotics",
            None,
        )
        is None
    )
    assert (
        parse_result(result("Acme Robotics careers", "https://acme.example"), "Acme", None) is None
    )


async def test_search_never_opens_results(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    route = respx_mock.get(BRAVE_URL).respond(
        200,
        json={
            "web": {
                "results": [
                    result(
                        "Marcus O'Neil - University Recruiter - Acme | LinkedIn",
                        "https://www.linkedin.com/in/marcusoneil-example",
                    )
                ]
            }
        },
    )
    found = await from_web_search(
        http, "brave-key", "Acme", ['"Acme" recruiter'], budget=a_budget()
    )
    assert [c.full_name for c in found] == ["Marcus O'Neil"]
    assert route.calls.last.request.headers["x-subscription-token"] == "brave-key"
    assert {c.request.url.host for c in respx_mock.calls} == {"api.search.brave.com"}


async def test_a_failing_query_skips_to_the_next(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    respx_mock.get(BRAVE_URL).mock(
        side_effect=[httpx.Response(401), httpx.Response(200, json={"web": {"results": []}})]
    )
    assert await from_web_search(http, "bad", "Acme", ["a", "b"], budget=a_budget()) == []


async def test_contact_searches_stop_when_the_budget_is_spent(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    route = respx_mock.get(BRAVE_URL).respond(
        200,
        json={
            "web": {
                "results": [
                    result("Marcus O'Neil - Recruiter - Acme | LinkedIn", "https://x.test/in/m")
                ]
            }
        },
    )

    found = await from_web_search(
        http, "brave-key", "Acme", ["a", "b", "c"], budget=a_budget(per_day=1)
    )

    assert [c.full_name for c in found] == ["Marcus O'Neil"]
    assert route.call_count == 1


async def test_contact_searches_stop_at_a_402(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    route = respx_mock.get(BRAVE_URL).respond(402)

    assert await from_web_search(http, "k", "Acme", ["a", "b"], budget=a_budget()) == []

    assert route.call_count == 1


async def test_result_urls_are_only_listed(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    route = respx_mock.get(BRAVE_URL).respond(
        200,
        json={
            "web": {
                "results": [
                    {"url": "https://job-boards.greenhouse.io/zylo/jobs/4471"},
                    {"title": "no url"},
                ]
            }
        },
    )
    urls = await result_urls(http, "brave-key", '"Engineer" "Zylo"', budget=a_budget())
    assert urls == ["https://job-boards.greenhouse.io/zylo/jobs/4471"]
    assert route.calls.last.request.headers["X-Subscription-Token"] == "brave-key"
    # Only the search API was asked; the results themselves were never opened.
    assert {c.request.url.host for c in respx_mock.calls} == {"api.search.brave.com"}
