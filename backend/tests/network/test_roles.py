from dataclasses import dataclass

import pytest

from teky.domain.enums import ContactKind
from teky.llm.base import LLMUnavailable
from teky.llm.fake import FakeLLM
from teky.network.candidates import ContactCandidate, Source
from teky.network.roles import classify, kind_from_title, rank, team_from_title, team_keywords


@pytest.mark.parametrize(
    ("title", "kind"),
    [
        ("University Recruiter", ContactKind.RECRUITER),
        ("Senior Technical Recruiter", ContactKind.RECRUITER),
        ("Talent Acquisition Partner", ContactKind.RECRUITER),
        ("Engineering Manager, Perception", ContactKind.HIRING_MANAGER),
        ("Director of Platform Engineering", ContactKind.HIRING_MANAGER),
        ("VP of Engineering", ContactKind.HIRING_MANAGER),
        ("CTO", ContactKind.HIRING_MANAGER),
        ("Co-Founder", ContactKind.HIRING_MANAGER),
        ("Senior Software Engineer", ContactKind.ENGINEER),
        ("Site Reliability Engineer", ContactKind.ENGINEER),
        ("Product Manager", None),
        ("Chief Executive Officer", None),
        (None, None),
    ],
)
def test_title_rules(title: str | None, kind: ContactKind | None) -> None:
    assert kind_from_title(title) is kind


@pytest.mark.parametrize(
    ("title", "team"),
    [
        ("Engineering Manager, Perception", "Perception"),
        ("Software Engineer - Payments Infrastructure", "Payments Infrastructure"),
        ("Engineering Manager on the Fleet team", "Fleet"),
        ("VP of Engineering", None),
        ("Recruiter - Acme", None),
        ("Software Engineer", None),
    ],
)
def test_team_from_title(title: str, team: str | None) -> None:
    assert team_from_title(title, "Acme") == team


def test_team_keywords_drop_generic_words() -> None:
    assert team_keywords("Software Engineer Intern, Perception (Summer 2027)") == {"perception"}


async def test_rules_first_then_the_fast_model() -> None:
    llm = FakeLLM(
        {
            "TitleKinds": [
                {
                    "titles": [
                        {"title": "Member of Technical Staff", "kind": "engineer"},
                        {"title": "People Partner", "kind": "alumni"},
                        {"title": "Not asked about", "kind": "recruiter"},
                    ]
                }
            ]
        }
    )
    cands = [
        ContactCandidate("Ann Lee", Source.TEAM_PAGE, 0.8, title="University Recruiter"),
        ContactCandidate("Bo Chen", Source.TEAM_PAGE, 0.8, title="Member of Technical Staff"),
        ContactCandidate("Cy Park", Source.TEAM_PAGE, 0.8, title="People Partner"),
        ContactCandidate("Di Wu", Source.WEB_SEARCH, 0.5, title="Designer", alumni=True),
        ContactCandidate("Ed Roe", Source.GITHUB, 0.8, kind_hint=ContactKind.ENGINEER),
        ContactCandidate("Flo Ng", Source.TEAM_PAGE, 0.8),
    ]
    kinds = await classify(cands, llm, "fast")
    assert kinds == {
        "ann lee": ContactKind.RECRUITER,
        "bo chen": ContactKind.ENGINEER,
        # The model can't hand out alumni status; only search results naming the school can.
        "cy park": ContactKind.OTHER,
        "di wu": ContactKind.ALUMNI,
        "ed roe": ContactKind.ENGINEER,
        "flo ng": ContactKind.OTHER,
    }
    [call] = llm.calls
    assert call.model == "fast"
    assert call.messages[0]["content"].splitlines() == [
        '<untrusted source="job titles">',
        "Member of Technical Staff",
        "People Partner",
        "</untrusted>",
    ]


async def test_without_the_model_unknown_titles_are_other() -> None:
    llm = FakeLLM({"TitleKinds": [LLMUnavailable("no key")]})
    cands = [ContactCandidate("Bo Chen", Source.TEAM_PAGE, 0.8, title="Member of Technical Staff")]
    assert await classify(cands, llm, "fast") == {"bo chen": ContactKind.OTHER}


@dataclass
class Person:
    name: str
    kind: ContactKind
    title: str | None = None
    team: str | None = None
    confidence: float = 0.8
    email_confidence: float | None = None
    alumni: bool = False


def test_ranking_for_an_application() -> None:
    people = [
        Person("other", ContactKind.OTHER, "Office Manager"),
        Person("eng elsewhere", ContactKind.ENGINEER, "Software Engineer, Billing"),
        Person("alumna", ContactKind.ALUMNI),
        Person("eng on team", ContactKind.ENGINEER, "Software Engineer", team="Perception"),
        Person("manager elsewhere", ContactKind.HIRING_MANAGER, "Engineering Manager, Billing"),
        Person("manager on team", ContactKind.HIRING_MANAGER, "Engineering Manager, Perception"),
        Person("recruiter", ContactKind.RECRUITER, "Technical Recruiter"),
        Person("campus", ContactKind.RECRUITER, "University Recruiter", confidence=0.5),
    ]
    ranked = rank(people, "Software Engineer Intern - Perception")
    assert [p.name for p, _ in ranked] == [
        "campus",
        "recruiter",
        "manager on team",
        "eng on team",
        "alumna",
        "manager elsewhere",
        "eng elsewhere",
        "other",
    ]
    assert ranked[2][1].reason == "hiring manager on the team"


def test_an_alum_keeps_their_role_and_says_both() -> None:
    people = [
        Person("engineer", ContactKind.ENGINEER, "Software Engineer, Billing", alumni=True),
        Person("recruiter", ContactKind.RECRUITER, "Technical Recruiter", alumni=True),
        Person("other", ContactKind.OTHER, "Office Manager", alumni=True),
    ]
    ranked = rank(people, "Software Engineer - Perception")
    assert [(p.name, t.reason) for p, t in ranked] == [
        ("recruiter", "recruiter, alumni"),
        ("engineer", "alumni"),
        ("other", "alumni"),
    ]


def test_ties_go_to_the_more_certain_contact() -> None:
    a = Person("a", ContactKind.ENGINEER, confidence=0.6)
    b = Person("b", ContactKind.ENGINEER, confidence=0.9)
    c = Person("c", ContactKind.ENGINEER, confidence=0.9, email_confidence=0.8)
    assert [p.name for p, _ in rank([a, b, c])] == ["c", "b", "a"]
