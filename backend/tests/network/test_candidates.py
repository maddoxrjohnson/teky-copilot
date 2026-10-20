import pytest

from teky.domain.contacts import contact_key, name_parts
from teky.domain.enums import ContactKind
from teky.network.candidates import ContactCandidate, Source, merge_candidates


@pytest.mark.parametrize(
    ("name", "key"),
    [
        ("Jane Doe", "jane doe"),
        ("Jane A. Doe", "jane doe"),
        ("  JANE   doe ", "jane doe"),
        ("José Álvarez", "jose alvarez"),
        ("Marcus O'Neil", "marcus oneil"),
        ("Robert Smith Jr.", "robert smith"),
        ("Cher", "cher"),
        ("Mary Smith-Jones", "mary smithjones"),
        ("Ana de la Cruz", "ana delacruz"),
        ("Ludwig van Beethoven", "ludwig vanbeethoven"),
    ],
)
def test_contact_key(name: str, key: str) -> None:
    assert contact_key(name) == key


def test_single_names_have_no_parts() -> None:
    assert name_parts("Cher") is None


def test_merge_fills_from_every_source() -> None:
    merged = merge_candidates(
        [
            ContactCandidate(
                "Jane Doe",
                Source.GITHUB,
                0.8,
                github_login="janedoe",
                email="jane@acme.example",
                kind_hint=ContactKind.ENGINEER,
            ),
            ContactCandidate("Jane A. Doe", Source.TEAM_PAGE, 0.85, title="VP of Engineering"),
            ContactCandidate(
                "Jane Doe",
                Source.WEB_SEARCH,
                0.6,
                title="Engineering Leader",
                linkedin_url="https://www.linkedin.com/in/jane-example",
                alumni=True,
            ),
            ContactCandidate("Priya Raman", Source.GITHUB, 0.65),
        ]
    )
    assert len(merged) == 2
    jane = merged[0]
    # The company's own page wins on title; everything else is filled in from the others.
    assert jane.title == "VP of Engineering"
    assert jane.full_name == "Jane A. Doe"
    assert jane.github_login == "janedoe"
    assert jane.email == "jane@acme.example"
    assert jane.linkedin_url == "https://www.linkedin.com/in/jane-example"
    assert jane.alumni
    assert jane.sources == [Source.TEAM_PAGE, Source.WEB_SEARCH, Source.GITHUB]
    assert jane.confidence > 0.85


def test_the_same_source_twice_is_not_extra_evidence() -> None:
    [merged] = merge_candidates(
        [
            ContactCandidate("Jane Doe", Source.TEAM_PAGE, 0.7),
            ContactCandidate("Jane Doe", Source.TEAM_PAGE, 0.85),
        ]
    )
    assert merged.confidence == 0.85
    assert merged.sources == [Source.TEAM_PAGE]
