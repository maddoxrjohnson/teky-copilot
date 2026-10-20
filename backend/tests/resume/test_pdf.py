from pathlib import Path

import pytest

from teky.resume.models import TailoredBullet
from teky.resume.pdf import missing_bullets, normalize_for_match, page_count
from tests.resume.samples import blank_pdf


@pytest.mark.parametrize("pages", [1, 3])
def test_page_count(tmp_path: Path, pages: int) -> None:
    assert page_count(blank_pdf(tmp_path / "x.pdf", pages)) == pages


@pytest.mark.parametrize(
    ("extracted", "source"),
    [
        ("Cut load time by 85%", "Cut load time by 85\\%"),
        ("cutting noisy-neighbor incidents\nby 70%", "cutting noisy-neighbor incidents by 70%"),
        ("F rameworks: FastAPI", "Frameworks: FastAPI"),
        ("e\ufb03cient pro\ufb01ling", "efficient profiling"),
        ("2020 \u2013 2024", "2020 - 2024"),
        ("registrar\u2019s rate limits", "registrar's rate limits"),
    ],
)
def test_normalize_for_match_absorbs_extraction_noise(extracted: str, source: str) -> None:
    assert normalize_for_match(extracted) == normalize_for_match(source)


def test_missing_bullets() -> None:
    present = TailoredBullet(fact_id="a", text="Built a rate-limiting service in Go")
    absent = TailoredBullet(fact_id="b", text="Led a team of 40 engineers")
    text = "Experience\n\u2022 Built a rate-limiting\nservice in Go backed by Redis"
    assert missing_bullets(text, [present, absent]) == [absent]


def bullet(fact_id: str, text: str) -> TailoredBullet:
    return TailoredBullet(fact_id=fact_id, text=text)


def test_symbols_that_change_the_claim_must_be_on_the_page() -> None:
    cpp = bullet("a", "Wrote the parser in C++")
    percent = bullet("b", "Cut latency by 70%")
    text = "Wrote the parser in C\nCut latency by 70"
    assert missing_bullets(text, [cpp, percent]) == [cpp, percent]
    assert missing_bullets("Wrote the parser in C++ Cut latency by 70%", [cpp, percent]) == []


def test_a_bullet_with_nothing_to_compare_is_missing() -> None:
    symbols = bullet("a", "✓ → ✓")
    assert missing_bullets("anything at all", [symbols]) == [symbols]


def test_a_bullet_inside_another_needs_its_own_copy_on_the_page() -> None:
    short = bullet("a", "Built a rate limiter")
    long = bullet("b", "Built a rate limiter in Go")
    assert missing_bullets("Built a rate limiter in Go", [short, long]) == [short]
    assert missing_bullets("Built a rate limiter in Go. Built a rate limiter", [short, long]) == []
