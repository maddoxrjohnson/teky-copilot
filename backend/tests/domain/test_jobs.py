import string

import pytest
from hypothesis import assume, given
from hypothesis import strategies as st

from teky.domain.enums import AtsProvider, JobSource
from teky.domain.jobs import (
    JobPosting,
    alias_of,
    company_match_key,
    dedupe_key,
    greenhouse_hosted_form,
    normalize_company_name,
    normalize_text,
)

words = st.lists(
    st.text(alphabet=string.ascii_letters + string.digits, min_size=1, max_size=8),
    min_size=1,
    max_size=6,
)
separators = st.text(alphabet=" \t\n" + string.punctuation, min_size=1, max_size=3)


@st.composite
def noisy(draw: st.DrawFn, parts: list[str]) -> str:
    seps = [draw(separators) for _ in parts]
    cased = [draw(st.sampled_from([w.lower(), w.upper(), w.title(), w])) for w in parts]
    lead = draw(st.text(alphabet=" " + string.punctuation, max_size=2))
    return lead + "".join(w + s for w, s in zip(cased, seps, strict=True))


@given(st.text())
def test_normalize_text_is_idempotent(value: str) -> None:
    once = normalize_text(value)
    assert normalize_text(once) == once


@given(st.data(), words)
def test_normalize_text_ignores_case_whitespace_and_punctuation(
    data: st.DataObject, parts: list[str]
) -> None:
    assert normalize_text(data.draw(noisy(parts))) == " ".join(parts).lower()


@pytest.mark.parametrize("value", [None, "", "   ", "--/--", "___"])
def test_blank_text_normalizes_to_empty(value: str | None) -> None:
    assert normalize_text(value) == ""


@pytest.mark.parametrize(
    ("a", "b"),
    [
        ("Café", "cafe"),
        ("Straße", "STRASSE"),
        ("ﬁnance", "finance"),
        ("Data_Engineer", "data engineer"),
        ("C++/Rust Engineer", "c rust engineer"),
    ],
)
def test_normalize_text_folds_unicode_and_separators(a: str, b: str) -> None:
    assert normalize_text(a) == normalize_text(b)


@pytest.mark.parametrize(
    ("a", "b"),
    [
        ("Яндекс", "Озон"),
        ("株式会社メルカリ", "株式会社ソニー"),
        ("ガス", "カス"),
        ("!!!", "???"),
    ],
)
def test_non_latin_and_symbol_names_stay_distinct(a: str, b: str) -> None:
    assert normalize_company_name(a)
    assert normalize_company_name(a) != normalize_company_name(b)


def test_non_latin_titles_give_distinct_keys() -> None:
    assert dedupe_key("Яндекс", "Инженер", None) != dedupe_key("Яндекс", "Аналитик", None)
    assert normalize_text("ЯНДЕКС  Инженер!") == "яндекс инженер"


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("Acme, Inc.", "acme"),
        ("ACME Corp", "acme"),
        ("Acme Co., Ltd.", "acme"),
        ("Acme Holdings LLC", "acme holdings"),
        ("Inc", "inc"),
        ("Co", "co"),
        ("Coinbase", "coinbase"),
        ("Inc. Magazine", "inc magazine"),
    ],
)
def test_company_suffixes_are_dropped_only_at_the_end(name: str, expected: str) -> None:
    assert normalize_company_name(name) == expected


@pytest.mark.parametrize(
    "name", ["Zephyr Corp International", "Acme Co Intl", "Zephyr Inc Careers"]
)
def test_match_key_floor_ignores_company_suffixes(name: str) -> None:
    assert company_match_key(name) != company_match_key(name.split(maxsplit=1)[0])


def test_match_key_still_drops_a_match_word_after_two_real_words() -> None:
    assert company_match_key("Northwind Traders International Inc") == "northwind traders"
    assert company_match_key("Contoso Labs Corp Careers") == "contoso labs"


@pytest.mark.parametrize("name", ["", "   "])
def test_match_key_of_a_blank_name_is_empty(name: str) -> None:
    assert company_match_key(name) == ""


@pytest.mark.parametrize(
    ("name", "candidates", "expected"),
    [
        ("Booz Allen Hamilton", ["Booz Allen"], "Booz Allen"),
        ("Orchard Lane Careers", ["Orchard Lane", "Orchard Group"], "Orchard Lane"),
        ("Northwind Traders International Inc", ["Northwind Traders"], "Northwind Traders"),
        (
            "Northwind Traders Careers",
            ["Northwind Traders", "Northwind Group"],
            "Northwind Traders",
        ),
        ("Northwind International", ["Northwind"], None),
        ("Northwind", ["Northwind International"], None),
        ("Northwind Intl", ["Northwind"], None),
        ("Northwind Careers", ["Northwind"], None),
        ("Zephyr International Inc", ["Zephyr"], None),
        ("Zephyr Corp International", ["Zephyr"], None),
        ("Acme Co Intl", ["Acme"], None),
        ("Booz Allen", ["Booz Allen Hamilton"], "Booz Allen Hamilton"),
        ("Booz Allen Hamilton Inc", ["Booz Allen"], "Booz Allen"),
        ("Booz Allen Hamilton", ["Booz Allen", "Booz Allen Hamilton Inc"], None),
        ("Booz Allen Hamilton", [], None),
        ("Harborview Health", ["Harborview Healthcare"], None),
        ("Larkspur Health", ["Larkspur HealthCare"], None),
        ("Orchard Lane", ["Orchard"], None),
        ("Zenith", ["Zenith Dental"], None),
        ("University of Elmwood Springs", ["University of Elmwood"], None),
        ("Contoso Labs", ["Contoso Labs Inc", "Contoso Labs Ltd"], None),
        ("Contoso Labs Inc", ["Contoso Labs Ltd"], "Contoso Labs Ltd"),
        ("Tailspin Global Business Travel", ["Tailspin"], None),
        ("Birch Institute for AI", ["Birch Institute"], None),
        ("Summit Dynamics", ["Summit Dynamics Mission Systems"], None),
        ("Summit Dynamics Information Technology", ["Summit Dynamics"], None),
        ("Quartz Packard", ["Quartz Packard Enterprise"], None),
        ("Granite State Health", ["Granite State"], None),
        ("Cedar Health South Coast", ["Cedar Health"], None),
        ("Lakeside National Bank", ["Lakeside National Bank of Dover"], None),
    ],
)
def test_alias_of_matches_only_unambiguous_variants(
    name: str, candidates: list[str], expected: str | None
) -> None:
    keyed = [(company_match_key(c), c) for c in candidates]
    assert alias_of(name, keyed) == expected


@given(st.data(), words, words, words)
def test_dedupe_key_survives_formatting_noise(
    data: st.DataObject, company: list[str], title: list[str], location: list[str]
) -> None:
    clean = dedupe_key(" ".join(company), " ".join(title), " ".join(location))
    messy = dedupe_key(
        data.draw(noisy(company)) + data.draw(st.sampled_from(["", " Inc.", ", LLC"])),
        data.draw(noisy(title)),
        data.draw(noisy(location)),
    )
    assert messy == clean


triples = st.tuples(st.text(), st.text(), st.text())


def _normalized(job: tuple[str, str, str]) -> tuple[str, str, str]:
    company, title, location = job
    return normalize_company_name(company), normalize_text(title), normalize_text(location)


@given(triples, triples)
def test_distinct_jobs_get_distinct_keys(a: tuple[str, str, str], b: tuple[str, str, str]) -> None:
    assume(_normalized(a) != _normalized(b))
    assert dedupe_key(*a) != dedupe_key(*b)


def test_fields_do_not_bleed_into_each_other() -> None:
    assert dedupe_key("Acme", "Engineer", None) != dedupe_key("Acme Engineer", "", None)
    assert dedupe_key("Acme", "Engineer", "Remote") != dedupe_key("Acme", "Engineer Remote", None)


@pytest.mark.parametrize(
    ("a", "b"),
    [
        (("Acme", "Backend Engineer", "Remote"), ("Acme", "Frontend Engineer", "Remote")),
        (("Acme", "Engineer", "New York"), ("Acme", "Engineer", "London")),
        (("Acme", "Engineer", "Remote"), ("Globex", "Engineer", "Remote")),
        (("Acme", "Engineer I", None), ("Acme", "Engineer II", None)),
    ],
)
def test_realistic_neighbours_differ(
    a: tuple[str, str, str | None], b: tuple[str, str, str | None]
) -> None:
    assert dedupe_key(*a) != dedupe_key(*b)


def test_missing_and_blank_location_are_the_same_job() -> None:
    assert dedupe_key("Acme", "Engineer", None) == dedupe_key("Acme", "Engineer", "  ")


def test_key_is_a_sha256_hex_digest() -> None:
    key = dedupe_key("Acme", "Engineer", None)
    assert len(key) == 64
    assert set(key) <= set(string.hexdigits.lower())


def test_posting_key_matches_the_function() -> None:
    posting = JobPosting(
        company_name="Acme, Inc.",
        title="Backend Engineer",
        location="Remote",
        apply_url="https://example.com/apply",
        source=JobSource.LINKEDIN,
        external_id="1",
        url="https://example.com/1",
    )
    assert posting.dedupe_key == dedupe_key("acme", "backend engineer", "remote")


GH = AtsProvider.GREENHOUSE
PAGE = "https://careers.acme-robotics.example/jobs/1?gh_jid=1"


def test_greenhouse_hosted_form_only_for_a_gh_jid_page_on_a_known_board() -> None:
    assert greenhouse_hosted_form(PAGE, GH, "1", GH, "acme") == (
        "https://job-boards.greenhouse.io/embed/job_app?for=acme&token=1"
    )
    assert greenhouse_hosted_form(PAGE.replace("gh_jid=1", "gh_jid=2"), GH, "1", GH, "acme") is None
    assert greenhouse_hosted_form(PAGE, GH, "1", GH, None) is None
    assert greenhouse_hosted_form(PAGE, GH, None, GH, "acme") is None
    assert greenhouse_hosted_form(PAGE, AtsProvider.LEVER, "1", GH, "acme") is None
    assert greenhouse_hosted_form(PAGE, GH, "1", AtsProvider.LEVER, "acme") is None
    assert greenhouse_hosted_form(PAGE, GH, "1", None, "acme") is None
    board = "https://job-boards.greenhouse.io/acme/jobs/1?gh_jid=1"
    assert greenhouse_hosted_form(board, GH, "1", GH, "acme") is None
    assert greenhouse_hosted_form(PAGE, GH, "1", GH, "a b&c") == (
        "https://job-boards.greenhouse.io/embed/job_app?for=a%20b%26c&token=1"
    )
