from datetime import UTC, datetime

import httpx
import pytest
import respx
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from teky.config import Settings
from teky.db.models import Company, Contact, Event
from teky.domain.enums import ContactKind, EmailStatus, EntityType
from teky.llm.fake import FakeLLM
from teky.network.brave import BRAVE_URL
from teky.network.email import HUNTER_API, Pattern
from teky.network.github import API as GITHUB
from teky.services.contacts import _Addresses, company_domain, discover_contacts
from teky.services.events import record_event
from teky.services.jobs import upsert_company
from tests.factories import make_application, make_job
from tests.fakes import a_budget
from tests.network.conftest import FakeMx, html, page

pytestmark = pytest.mark.db

SITE = "https://acme.example"


@pytest.fixture
def sessions(db: AsyncSession) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(
        bind=db.bind, expire_on_commit=False, join_transaction_mode="create_savepoint"
    )


@pytest.fixture
def keyed(settings: Settings) -> Settings:
    return settings.model_copy(
        update={
            "brave_api_key": SecretStr("brave"),
            "github_token": SecretStr("gh"),
            "hunter_api_key": SecretStr("hunter"),
            "llm_model_fast": "fast",
        }
    )


def mock_site(respx_mock: respx.MockRouter) -> None:
    respx_mock.get(f"{SITE}/robots.txt").respond(200, text="User-agent: *\nDisallow: /private\n")
    respx_mock.get(f"{SITE}/").mock(return_value=html(page("home.html")))
    respx_mock.get(f"{SITE}/company/team").mock(return_value=html(page("team.html")))
    respx_mock.get(f"{SITE}/about").mock(return_value=html(page("about.html")))
    respx_mock.route(host="acme.example").respond(404)


def mock_github(respx_mock: respx.MockRouter) -> None:
    respx_mock.get(f"{GITHUB}/orgs/acme").respond(
        200, json={"login": "acme", "name": "Acme Robotics", "blog": "acme.example"}
    )
    respx_mock.get(f"{GITHUB}/orgs/acme/members").respond(200, json=[{"login": "priya"}])
    respx_mock.get(f"{GITHUB}/orgs/acme/repos").respond(200, json=[])
    respx_mock.get(f"{GITHUB}/users/priya").respond(
        200,
        json={
            "login": "priya",
            "type": "User",
            "name": "Priya Raman",
            "email": "praman@acme.example",
            "html_url": "https://github.com/priya",
        },
    )
    respx_mock.route(host="api.github.com").respond(404)


def mock_search(respx_mock: respx.MockRouter) -> respx.Route:
    return respx_mock.get(BRAVE_URL).respond(
        200,
        json={
            "web": {
                "results": [
                    {
                        "title": "Kim Nguyen - Software Engineer - Acme Robotics | LinkedIn",
                        "url": "https://www.linkedin.com/in/kim-nguyen-example",
                        "description": "Acme Robotics · Northfield State University · Pittsburgh",
                    }
                ]
            }
        },
    )


def mock_hunter(respx_mock: respx.MockRouter, verdicts: dict[str, str]) -> respx.Route:
    respx_mock.get(f"{HUNTER_API}/domain-search").respond(
        200,
        json={
            "data": {
                "pattern": None,
                "emails": [
                    {"value": "tbecker@acme.example", "first_name": "Tom", "last_name": "Becker"}
                ],
            }
        },
    )

    def verify(request: httpx.Request) -> httpx.Response:
        status = verdicts.get(request.url.params["email"], "unknown")
        return httpx.Response(200, json={"data": {"status": status, "score": 90}})

    return respx_mock.get(f"{HUNTER_API}/email-verifier").mock(side_effect=verify)


def about_page_people(llm: FakeLLM) -> None:
    llm.add(
        "PagePeople",
        {"people": [{"name": "Lena Fischer", "title": "Chief Executive Officer"}]},
    )
    llm.add("TitleKinds", {"titles": [{"title": "Chief Executive Officer", "kind": "other"}]})


async def test_discovers_ranks_and_stores_contacts(
    db: AsyncSession,
    sessions: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    respx_mock: respx.MockRouter,
    keyed: Settings,
) -> None:
    company = await upsert_company(db, "Acme Robotics", domain="acme.example")
    job = await make_job(db, "Software Engineer Intern - Perception", company="Acme Robotics")
    app = await make_application(db, job)
    mock_site(respx_mock)
    mock_github(respx_mock)
    search = mock_search(respx_mock)
    verifier = mock_hunter(respx_mock, {"jose.alvarez@acme.example": "invalid"})
    llm = FakeLLM()
    about_page_people(llm)
    mx = FakeMx({"acme.example": True})

    ranked = await discover_contacts(
        sessions,
        company.id,
        app.id,
        http=http,
        budget=a_budget(),
        llm=llm,
        settings=keyed,
        school="Northfield State University",
        mx_check=mx,
    )

    names = [(c.full_name, t.reason) for c, t in ranked]
    assert names == [
        ("Marcus O'Neil", "university recruiter"),
        ("José Álvarez", "hiring manager on the team"),
        ("Priya Raman", "engineer on the team"),
        ("Kim Nguyen", "alumni"),
        ("Jane Doe", "hiring manager"),
        ("Lena Fischer", "other"),
    ]
    by_name = {c.full_name: c for c, _ in ranked}

    priya = by_name["Priya Raman"]
    assert priya.source == "team_page,github"
    assert priya.github_login == "priya"
    assert priya.team == "Perception"
    assert priya.kind is ContactKind.ENGINEER

    # Published addresses and Hunter's teach the domain's pattern (flast), so guesses follow it.
    jane = by_name["Jane Doe"]
    assert jane.email == "jdoe@acme.example"
    assert jane.linkedin_url == "https://www.linkedin.com/in/jane-doe-acme"
    marcus = by_name["Marcus O'Neil"]
    assert (marcus.email, marcus.email_status) == ("marcus.oneil@acme.example", EmailStatus.LIKELY)

    jose = by_name["José Álvarez"]
    assert (jose.email, jose.email_status) == ("jalvarez@acme.example", EmailStatus.LIKELY)

    kim = by_name["Kim Nguyen"]
    assert kim.kind is ContactKind.ALUMNI
    assert kim.alumni
    assert [c.full_name for c in by_name.values() if c.alumni] == ["Kim Nguyen"]
    assert kim.linkedin_url == "https://www.linkedin.com/in/kim-nguyen-example"

    queries = [c.request.url.params["q"] for c in search.calls]
    assert '"Acme Robotics" Perception engineering manager' in queries
    assert '"Acme Robotics" "Northfield State University"' in queries
    assert len(verifier.calls) == keyed.contacts_hunter_verify_limit
    hosts = {c.request.url.host for c in respx_mock.calls}
    assert not any("linkedin" in host for host in hosts)

    stored = list(await db.scalars(select(Contact).where(Contact.company_id == company.id)))
    assert len(stored) == 6
    kinds = list(
        await db.scalars(
            select(Event.kind).where(
                Event.entity_id.in_([c.id for c in stored]), Event.kind == "discovered"
            )
        )
    )
    assert len(kinds) == 6
    run = await db.scalar(select(Event).where(Event.entity_id == company.id))
    assert run is not None
    assert (run.payload["created"], run.payload["updated"]) == (6, 0)
    # The same result came back for every query; merging folds them into one person.
    assert run.payload["by_source"] == {"github": 1, "team_page": 5, "web_search": 4}


async def test_verifier_verdicts_are_stored(
    db: AsyncSession,
    sessions: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    respx_mock: respx.MockRouter,
    keyed: Settings,
) -> None:
    company = await upsert_company(db, "Acme Robotics", domain="acme.example")
    mock_site(respx_mock)
    mock_github(respx_mock)
    mock_search(respx_mock)
    mock_hunter(respx_mock, {"jdoe@acme.example": "valid", "marcus.oneil@acme.example": "invalid"})
    llm = FakeLLM()
    about_page_people(llm)
    settings = keyed.model_copy(update={"contacts_hunter_verify_limit": 10})

    ranked = await discover_contacts(
        sessions,
        company.id,
        http=http,
        budget=a_budget(),
        llm=llm,
        settings=settings,
        mx_check=FakeMx({"acme.example": True}),
    )

    by_name = {c.full_name: c for c, _ in ranked}
    assert by_name["Jane Doe"].email_status is EmailStatus.VERIFIED
    assert by_name["Marcus O'Neil"].email_status is EmailStatus.INVALID
    assert by_name["Marcus O'Neil"].email_confidence == 0.0


async def test_rediscovery_keeps_what_the_user_corrected(
    db: AsyncSession,
    sessions: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    respx_mock: respx.MockRouter,
    settings: Settings,
) -> None:
    company = await upsert_company(db, "Acme Robotics", domain="acme.example")
    jane = Contact(
        company_id=company.id,
        full_name="Jane Doe",
        title="Head of Engineering",
        kind=ContactKind.HIRING_MANAGER,
        email="jane@acme.example",
        email_status=EmailStatus.VERIFIED,
        source="manual",
        confidence=1.0,
        edited_at=datetime.now(UTC),
    )
    db.add(jane)
    await db.flush()
    mock_site(respx_mock)
    respx_mock.route(host="api.github.com").respond(404)
    llm = FakeLLM()
    about_page_people(llm)

    # No search or Hunter keys: those sources are skipped, and guesses stay unverified.
    ranked = await discover_contacts(
        sessions,
        company.id,
        http=http,
        budget=a_budget(),
        llm=llm,
        settings=settings,
        mx_check=FakeMx({"acme.example": True}),
    )

    await db.refresh(jane)
    assert (jane.title, jane.email) == ("Head of Engineering", "jane@acme.example")
    assert jane.source == "manual,team_page"
    assert jane.linkedin_url == "https://www.linkedin.com/in/jane-doe-acme"
    hosts = {c.request.url.host for c in respx_mock.calls}
    assert "api.search.brave.com" not in hosts
    assert "api.hunter.io" not in hosts
    # Jane's corrected address (first) and Marcus's published one (first.last) tie, one each.
    jose = next(c for c, _ in ranked if c.full_name == "José Álvarez")
    assert (jose.email, jose.email_status) == ("jose.alvarez@acme.example", EmailStatus.UNVERIFIED)
    assert jose.email_confidence is not None
    assert jose.email_confidence < 0.5

    again = FakeLLM()
    about_page_people(again)
    await discover_contacts(
        sessions,
        company.id,
        http=http,
        budget=a_budget(),
        llm=again,
        settings=settings,
        mx_check=FakeMx({"acme.example": True}),
    )
    count = len(list(await db.scalars(select(Contact).where(Contact.company_id == company.id))))
    assert count == len(ranked)


async def test_a_domain_without_mail_gets_no_guesses(
    db: AsyncSession,
    sessions: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    respx_mock: respx.MockRouter,
    settings: Settings,
) -> None:
    company = await upsert_company(db, "Acme Robotics", domain="www.acme.example")
    mock_site(respx_mock)
    respx_mock.route(host="api.github.com").respond(404)
    llm = FakeLLM()
    about_page_people(llm)

    ranked = await discover_contacts(
        sessions,
        company.id,
        http=http,
        budget=a_budget(),
        llm=llm,
        settings=settings,
        mx_check=FakeMx({"acme.example": False}),
    )

    jose = next(c for c, _ in ranked if c.full_name == "José Álvarez")
    assert (jose.email, jose.email_status) == (None, EmailStatus.INVALID)


async def test_the_github_org_site_supplies_a_missing_domain(
    db: AsyncSession,
    sessions: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    respx_mock: respx.MockRouter,
    settings: Settings,
) -> None:
    company = await upsert_company(db, "Acme Robotics")
    mock_github(respx_mock)
    mock_site(respx_mock)
    llm = FakeLLM()
    about_page_people(llm)

    await discover_contacts(
        sessions,
        company.id,
        http=http,
        budget=a_budget(),
        llm=llm,
        settings=settings,
        mx_check=FakeMx(),
    )

    await db.refresh(company)
    assert company.domain == "acme.example"
    assert any(c.request.url.host == "acme.example" for c in respx_mock.calls)


async def test_a_broken_source_does_not_stop_the_others(
    db: AsyncSession,
    sessions: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    respx_mock: respx.MockRouter,
    settings: Settings,
) -> None:
    company = await upsert_company(db, "Acme Robotics", domain="acme.example")
    mock_site(respx_mock)
    respx_mock.get(f"{GITHUB}/orgs/acme").respond(
        200, json={"login": "acme", "name": "Acme Robotics", "blog": "acme.example"}
    )
    respx_mock.route(host="api.github.com").respond(200, json={"unexpected": "shape"})
    llm = FakeLLM()
    about_page_people(llm)

    ranked = await discover_contacts(
        sessions,
        company.id,
        http=http,
        budget=a_budget(),
        llm=llm,
        settings=settings,
        mx_check=FakeMx(),
    )

    assert len(ranked) == 5
    run = await db.scalar(select(Event).where(Event.entity_id == company.id))
    assert run is not None
    assert "github" in run.payload["errors"]


@pytest.mark.parametrize(
    ("domain", "careers_url", "expected"),
    [
        ("acme.example", None, "acme.example"),
        ("https://www.acme.example/", None, "acme.example"),
        (None, "https://careers.acme.example/jobs", "acme.example"),
        (None, "https://boards.greenhouse.io/acme", None),
        (None, "https://www.linkedin.com/company/acme", None),
        (None, None, None),
    ],
)
def test_company_domain(domain: str | None, careers_url: str | None, expected: str | None) -> None:
    company = Company(name="Acme", normalized_name="acme", domain=domain, careers_url=careers_url)
    assert company_domain(company) == expected


async def test_a_bounced_address_is_not_brought_back_by_rediscovery(
    db: AsyncSession,
    sessions: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    respx_mock: respx.MockRouter,
    settings: Settings,
) -> None:
    company = await upsert_company(db, "Acme Robotics", domain="acme.example")
    mock_site(respx_mock)
    respx_mock.route(host="api.github.com").respond(404)

    async def discover() -> Contact:
        llm = FakeLLM()
        about_page_people(llm)
        ranked = await discover_contacts(
            sessions,
            company.id,
            http=http,
            budget=a_budget(),
            llm=llm,
            settings=settings,
            mx_check=FakeMx({"acme.example": True}),
        )
        return next(c for c, _ in ranked if c.full_name == "José Álvarez")

    jose = await discover()
    assert jose.email is not None
    # What the reply tracker does when the email to José comes back.
    contact = await db.get_one(Contact, jose.id)
    contact.email_status = EmailStatus.INVALID
    record_event(db, EntityType.CONTACT, jose.id, "email_bounced", {"email": jose.email})
    await db.flush()

    again = await discover()

    assert (again.email, again.email_status) == (jose.email, EmailStatus.INVALID)


async def test_hunter_is_not_paid_twice_for_the_same_address(
    db: AsyncSession,
    sessions: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    respx_mock: respx.MockRouter,
    keyed: Settings,
) -> None:
    company = await upsert_company(db, "Acme Robotics", domain="acme.example")
    mock_site(respx_mock)
    mock_github(respx_mock)
    mock_search(respx_mock)
    verifier = mock_hunter(respx_mock, {})
    settings = keyed.model_copy(update={"contacts_hunter_verify_limit": 10})

    for _ in range(2):
        llm = FakeLLM()
        about_page_people(llm)
        await discover_contacts(
            sessions,
            company.id,
            http=http,
            budget=a_budget(),
            llm=llm,
            settings=settings,
            mx_check=FakeMx({"acme.example": True}),
        )

    asked = [c.request.url.params["email"] for c in verifier.calls]
    assert asked
    assert len(asked) == len(set(asked))


async def test_only_confirmed_stored_addresses_teach_the_pattern() -> None:
    guessed = Contact(
        full_name="Tom Becker",
        email="tbecker@acme.example",
        email_status=EmailStatus.UNVERIFIED,
        # Edited, but only the title: the address is still Teky's own guess.
        edited_at=datetime.now(UTC),
    )
    confirmed = Contact(
        full_name="Ann Lee", email="ann.lee@acme.example", email_status=EmailStatus.VERIFIED
    )

    learned = await _Addresses.learn("acme.example", [], [guessed], None, FakeMx())
    assert learned.pattern is None
    learned = await _Addresses.learn("acme.example", [], [guessed, confirmed], None, FakeMx())
    assert learned.pattern is not None
    assert learned.pattern.pattern is Pattern.FIRST_DOT_LAST
