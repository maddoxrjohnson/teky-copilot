import httpx
import pytest
import respx

from teky.llm.base import LLMUnavailable
from teky.llm.fake import FakeLLM
from teky.network.candidates import looks_like_name
from teky.network.fetch import PageFetcher
from teky.network.pages import (
    PagePeople,
    extract_with_llm,
    from_team_pages,
    parse_people_cards,
    people_page_links,
)
from tests.network.conftest import html, page

SITE = "https://acme.example"


def allow_all(respx_mock: respx.MockRouter) -> None:
    respx_mock.get(f"{SITE}/robots.txt").respond(404)


def test_cards_give_names_titles_and_links() -> None:
    people = parse_people_cards(page("team.html"), f"{SITE}/company/team")
    by_name = {p.full_name: p for p in people}
    assert list(by_name) == ["Jane Doe", "Marcus O'Neil", "Priya Raman", "José Álvarez"]
    jane = by_name["Jane Doe"]
    assert jane.title == "VP of Engineering"
    assert jane.linkedin_url == "https://www.linkedin.com/in/jane-doe-acme"
    assert jane.github_login == "janedoe"
    assert by_name["Marcus O'Neil"].email == "marcus.oneil@acme.example"
    assert by_name["Marcus O'Neil"].title == "University Recruiter"


def test_a_lone_name_like_heading_is_not_a_person() -> None:
    body = "<html><body><h2>Grace Hopper</h2><p>Our flagship sorter is named after her.</p>"
    assert parse_people_cards(body, SITE) == []


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Jane Doe", True),
        ("José Álvarez", True),
        ("Mary-Kate O'Brien", True),
        ("Ana M. Silva", True),
        ("Meet The Team", False),
        ("Software Engineer", False),
        ("University Recruiter", False),
        ("Trusted By Shippers 2024", False),
        ("jane doe", False),
        ("Madonna", False),
    ],
)
def test_looks_like_name(text: str, expected: bool) -> None:
    assert looks_like_name(text) is expected


def test_links_stay_on_the_company_site() -> None:
    links = people_page_links(page("home.html"), f"{SITE}/", "acme.example")
    assert links == [f"{SITE}/company/team", f"{SITE}/about"]


async def test_llm_names_must_appear_on_the_page() -> None:
    llm = FakeLLM(
        {
            "PagePeople": [
                {
                    "people": [
                        {"name": "Lena Fischer", "title": "Chief Executive Officer"},
                        {"name": "Tom Becker", "title": "CTO"},
                        # Not on the page at all, and a real name with a made-up title.
                        {"name": "Alan Turing", "title": "Chief Scientist"},
                        {"name": "Tom Becker", "title": "Head of Robotics"},
                    ]
                }
            ]
        }
    )
    people = await extract_with_llm(llm, "fast", page("about.html"), f"{SITE}/about")
    assert [(p.full_name, p.title) for p in people] == [
        ("Lena Fischer", "Chief Executive Officer"),
        ("Tom Becker", "CTO"),
        ("Tom Becker", None),
    ]
    assert llm.calls[0].model == "fast"
    assert "Pittsburgh" in llm.calls[0].messages[0]["content"]


async def test_team_pages_follow_site_links_and_never_linkedin(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    allow_all(respx_mock)
    respx_mock.get(f"{SITE}/").mock(return_value=html(page("home.html")))
    team = respx_mock.get(f"{SITE}/company/team").mock(return_value=html(page("team.html")))
    respx_mock.get(f"{SITE}/about").mock(return_value=html(page("about.html")))
    respx_mock.route(host="acme.example").respond(404)
    llm = FakeLLM({"PagePeople": [PagePeople(people=[])]})

    people = await from_team_pages(
        PageFetcher(http), "acme.example", careers_url=None, llm=llm, model="fast", max_pages=8
    )

    assert team.called
    assert {p.full_name for p in people} >= {"Jane Doe", "Priya Raman"}
    assert next(p for p in people if p.full_name == "Jane Doe").linkedin_url
    hosts = {call.request.url.host for call in respx_mock.calls}
    assert hosts == {"acme.example"}
    # Only the about page fell back to the model; the team page parsed on its own.
    assert len(llm.calls) == 1


async def test_robots_disallow_is_honored(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    respx_mock.get(f"{SITE}/robots.txt").respond(
        200, text="User-agent: *\nDisallow: /company/\nDisallow: /about\n"
    )
    respx_mock.get(f"{SITE}/").mock(return_value=html(page("home.html")))
    team = respx_mock.get(f"{SITE}/company/team").mock(return_value=html(page("team.html")))
    about = respx_mock.get(f"{SITE}/about").mock(return_value=html(page("about.html")))
    respx_mock.route(host="acme.example").respond(404)

    people = await from_team_pages(
        PageFetcher(http),
        "acme.example",
        careers_url=None,
        llm=FakeLLM({"PagePeople": [LLMUnavailable("no key")] * 8}),
        model="fast",
        max_pages=8,
    )

    assert people == []
    assert not team.called
    assert not about.called


async def test_a_malformed_careers_url_still_searches_the_site(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    home = respx_mock.get(f"{SITE}/").respond(200, text="<html></html>")
    respx_mock.route(host="acme.example").respond(404)

    people = await from_team_pages(
        PageFetcher(http),
        "acme.example",
        careers_url="http://[::1",
        llm=FakeLLM({}),
        model="fast",
        max_pages=8,
    )

    assert people == []
    assert home.called


async def test_robots_rules_for_teky_apply(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    respx_mock.get(f"{SITE}/robots.txt").respond(
        200, text="User-agent: Teky\nDisallow: /\n\nUser-agent: *\nAllow: /\n"
    )
    fetcher = PageFetcher(http)
    assert not await fetcher.allowed(httpx.URL(f"{SITE}/team"))


async def test_an_unreachable_robots_txt_keeps_teky_away(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    respx_mock.get(f"{SITE}/robots.txt").respond(503)
    team = respx_mock.get(f"{SITE}/team").mock(return_value=html(page("team.html")))
    assert await PageFetcher(http).get(f"{SITE}/team") is None
    assert not team.called


async def test_blocked_hosts_are_refused_before_robots(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    fetcher = PageFetcher(http)
    assert await fetcher.get("https://www.linkedin.com/company/acme/people") is None
    assert not respx_mock.calls


async def test_a_redirect_to_linkedin_is_not_followed(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    allow_all(respx_mock)
    respx_mock.get(f"{SITE}/team").respond(
        301, headers={"Location": "https://www.linkedin.com/company/acme/people"}
    )
    assert await PageFetcher(http).get(f"{SITE}/team") is None
    assert all(call.request.url.host == "acme.example" for call in respx_mock.calls)


async def test_robots_is_asked_about_every_redirect_hop(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    respx_mock.get(f"{SITE}/robots.txt").respond(200, text="User-agent: *\nDisallow: /internal\n")
    respx_mock.get(f"{SITE}/team").respond(302, headers={"Location": "/internal/people"})
    hidden = respx_mock.get(f"{SITE}/internal/people").mock(return_value=html(page("team.html")))

    assert await PageFetcher(http).get(f"{SITE}/team") is None
    assert not hidden.called


async def test_a_cross_site_redirect_checks_the_new_sites_robots_first(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    allow_all(respx_mock)
    respx_mock.get(f"{SITE}/team").respond(301, headers={"Location": "https://other.example/t"})
    respx_mock.get("https://other.example/robots.txt").respond(
        200, text="User-agent: *\nDisallow: /\n"
    )
    target = respx_mock.get("https://other.example/t").mock(return_value=html(page("team.html")))

    assert await PageFetcher(http).get(f"{SITE}/team") is None
    assert not target.called


async def test_allowed_redirects_are_followed(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    allow_all(respx_mock)
    respx_mock.get(f"{SITE}/team").respond(301, headers={"Location": f"{SITE}/company/team"})
    respx_mock.get(f"{SITE}/company/team").mock(return_value=html(page("team.html")))

    response = await PageFetcher(http).get(f"{SITE}/team")
    assert response is not None
    assert response.url.path == "/company/team"
