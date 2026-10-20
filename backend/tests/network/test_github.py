import httpx
import pytest
import respx

from teky.domain.enums import ContactKind
from teky.network.github import API, from_github, org_site

ORG = {"login": "acme-robotics", "name": "Acme Robotics", "blog": "https://www.acme.example"}


def user(login: str, name: str | None, **extra: object) -> dict[str, object]:
    return {
        "login": login,
        "type": "User",
        "name": name,
        "html_url": f"https://github.com/{login}",
        **extra,
    }


def mock_org(respx_mock: respx.MockRouter) -> None:
    respx_mock.get(f"{API}/orgs/acme").respond(404)
    respx_mock.get(f"{API}/orgs/acmerobotics").respond(404)
    respx_mock.get(f"{API}/orgs/acme-robotics").respond(200, json=ORG)
    respx_mock.get(f"{API}/orgs/acme-robotics/members").respond(200, json=[{"login": "janedoe"}])
    respx_mock.get(f"{API}/orgs/acme-robotics/repos").respond(
        200,
        json=[
            {"name": "sorter", "fork": False, "stargazers_count": 40},
            {"name": "forked-lib", "fork": True, "stargazers_count": 900},
        ],
    )
    respx_mock.get(f"{API}/repos/acme-robotics/sorter/contributors").respond(
        200,
        json=[
            {"login": "janedoe", "type": "User"},
            {"login": "priya", "type": "User"},
            {"login": "drive-by", "type": "User"},
            {"login": "dependabot[bot]", "type": "Bot"},
        ],
    )
    respx_mock.get(f"{API}/users/janedoe").respond(
        200,
        json=user("janedoe", "Jane Doe", email=None, company="Acme", bio="Northfield State '19"),
    )
    respx_mock.get(f"{API}/users/priya").respond(
        200, json=user("priya", "Priya Raman", email="priya@acme.example", company="@acme-robotics")
    )
    respx_mock.get(f"{API}/users/drive-by").respond(
        200, json=user("drive-by", "Sam Stranger", email="sam@example.com", company="Initech")
    )


async def test_members_and_employed_contributors(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    mock_org(respx_mock)
    people, site = await from_github(
        http, "Acme Robotics", "acme.example", token="ghp_test", max_users=30
    )

    assert site == "acme.example"
    assert [(p.full_name, p.github_login, p.email) for p in people] == [
        ("Jane Doe", "janedoe", None),
        ("Priya Raman", "priya", "priya@acme.example"),
    ]
    assert all(p.kind_hint is ContactKind.ENGINEER for p in people)
    assert people[0].confidence > people[1].confidence
    forks = [c for c in respx_mock.calls if "forked-lib" in str(c.request.url)]
    assert not forks
    auth = {c.request.headers.get("authorization") for c in respx_mock.calls}
    assert auth == {"Bearer ghp_test"}


async def test_a_bio_naming_the_users_school_marks_an_alum(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    mock_org(respx_mock)
    people, _ = await from_github(
        http, "Acme Robotics", "acme.example", token=None, max_users=30, school="Northfield State"
    )
    assert [(p.full_name, p.alumni) for p in people] == [
        ("Jane Doe", True),
        ("Priya Raman", False),
    ]


async def test_an_org_whose_site_is_elsewhere_is_not_theirs(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    respx_mock.get(f"{API}/orgs/acme").respond(
        200, json={"login": "acme", "name": "Acme", "blog": "https://acme-games.example"}
    )
    respx_mock.route(host="api.github.com").respond(404)
    people, site = await from_github(http, "Acme", "acme.example", token=None, max_users=30)
    assert (people, site) == ([], None)


async def test_rate_limit_stops_quietly(
    http: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    respx_mock.get(f"{API}/orgs/acme").respond(403, headers={"X-RateLimit-Remaining": "0"})
    people, _ = await from_github(http, "Acme", None, token=None, max_users=30)
    assert people == []


@pytest.mark.parametrize(
    ("blog", "expected"),
    [
        ("https://acme.example", "acme.example"),
        ("www.acmerobotics.com", "acmerobotics.com"),
        ("https://acme.co.uk/", "acme.co.uk"),
        ("https://medium.com/acme-robotics", None),
        ("https://acme.github.io", None),
        ("https://x.com/acme", None),
        ("https://linktr.ee/acme", None),
        ("https://acme.notion.site", None),
        ("https://unrelated-agency.com", None),
    ],
)
def test_only_the_companys_own_site_is_taken_as_its_domain(blog: str, expected: str | None) -> None:
    assert org_site(blog, "Acme Robotics", "acme-robotics") == expected
