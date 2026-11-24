from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from teky.ats import AtsJob, resolve
from teky.ats.resolver import countries, location_agreement, same_city, title_similarity
from teky.domain.enums import AtsProvider, JobSource, Workplace
from tests.factories import posting

THRESHOLD = 0.82
SEEN = datetime(2026, 10, 18, tzinfo=UTC)


def ats_job(title: str, location: str | None = "San Francisco, CA", **overrides: Any) -> AtsJob:
    fields: dict[str, Any] = {
        "provider": AtsProvider.GREENHOUSE,
        "slug": "acme",
        "job_id": title + str(location),
        "title": title,
        "location": location,
        "workplace": Workplace.UNKNOWN,
        "description_text": None,
        "apply_url": f"https://boards.greenhouse.io/acme/jobs/{abs(hash(title + str(location)))}",
        "posted_at": None,
    }
    return AtsJob(**(fields | overrides))


def alert(title: str, location: str | None = "San Francisco, CA", **overrides: Any) -> Any:
    return posting(
        title=title,
        location=location,
        source=JobSource.LINKEDIN,
        apply_url="https://www.linkedin.com/jobs/view/1",
        url="https://www.linkedin.com/jobs/view/1",
        **overrides,
    )


@dataclass(frozen=True)
class Case:
    title: str
    location: str | None
    candidate_title: str
    candidate_location: str | None
    matches: bool


CASES = [
    Case("Software Engineer", "San Francisco, CA", "Software Engineer", "San Francisco, CA", True),
    Case("Software Engineer I", "San Francisco, CA", "Software Engineer, New Grad", None, True),
    Case("Software Engineer - New Grad", "Seattle, WA", "Software Engineer I", "Seattle, WA", True),
    Case("Sr. Backend Engineer", "Remote", "Senior Backend Engineer", "Remote - US", True),
    Case("SWE Intern (Summer 2027)", "NYC", "Software Engineer Intern, Summer 2027",
         "New York, NY", True),
    Case("ML Engineer", "Remote", "Machine Learning Engineer", "Remote (United States)", True),
    Case("Platform Software Engineer", "Austin, TX", "Software Engineer, Platform", "Austin, Texas",
         True),
    Case("Software Engineer", "San Francisco, CA", "Software Engineer",
         "US-CA-San Francisco", True),
    Case("Software Engineer, Backend", None, "Software Engineer - Backend", "New York, NY", True),
    # Level clashes: the same words at another level are another job.
    Case("Senior Software Engineer", "San Francisco, CA", "Software Engineer, New Grad",
         "San Francisco, CA", False),
    Case("Software Engineer II", "San Francisco, CA", "Software Engineer III",
         "San Francisco, CA", False),
    Case("Software Engineer Intern", "San Francisco, CA", "Software Engineer",
         "San Francisco, CA", False),
    Case("Staff Software Engineer", "San Francisco, CA", "Senior Software Engineer",
         "San Francisco, CA", False),
    Case("Software Engineer", "San Francisco, CA", "Senior Software Engineer",
         "San Francisco, CA", False),
    # Same level, different job.
    Case("Software Engineer, Backend", "San Francisco, CA", "Software Engineer, Frontend",
         "San Francisco, CA", False),
    Case("Software Engineer", "San Francisco, CA", "Software Engineer, Machine Learning",
         "San Francisco, CA", False),
    Case("Data Engineer", "Austin, TX", "Data Scientist", "Austin, TX", False),
    Case("Software Engineer", "San Francisco, CA", "Engineering Manager", "San Francisco, CA",
         False),
    # A longer title is another role, even with nothing else to choose from.
    Case("Security Engineer", "Austin, TX", "Security Engineer Manager", "Austin, TX", False),
    Case("Machine Learning Engineer", "Austin, TX", "Machine Learning Engineer Manager",
         "Austin, TX", False),
    Case("Software Engineer", "Austin, TX", "Software Engineer, Android", "Austin, TX", False),
    Case("Software Engineer", "Austin, TX", "Software Engineer, Tools", "Austin, TX", False),
    Case("Software Engineer, ML", "Austin, TX", "Software Engineer, ML Infrastructure",
         "Austin, TX", False),
    Case("Software Engineer, iOS", "Austin, TX", "Software Engineer, Android", "Austin, TX",
         False),
    # Same title somewhere else.
    Case("Software Engineer", "Austin, TX", "Software Engineer", "London, United Kingdom", False),
    Case("Software Engineer", "San Diego, CA", "Software Engineer", "San Francisco, CA", False),
    Case("Software Engineer", "Portland, OR", "Software Engineer", "Portland, ME", False),
    # Titles outside engineering, at levels past the first job.
    Case("Senior Business Analyst", "Madison, WI", "Senior Business Analyst", "Madison, WI", True),
    Case("Sr. Business Analyst", "Madison, WI", "Senior Business Analyst", "Madison, WI", True),
    Case("Sr BA", "Madison, WI", "Senior Business Analyst", "Madison, WI", True),
    Case("BSA", "Madison, WI", "Business Systems Analyst", "Madison, WI", True),
    Case("Lead Business Analyst", "Madison, WI", "Senior Business Analyst", "Madison, WI", False),
    Case("Principal Business Analyst", "Madison, WI", "Business Analyst", "Madison, WI", False),
    Case("Senior Associate, Business Analysis", "Madison, WI", "Associate, Business Analysis",
         "Madison, WI", False),
    Case("Business Analyst", "Madison, WI", "Business Analyst Manager", "Madison, WI", False),
    Case("Business Analyst", "Madison, WI", "Director, Business Analysis", "Madison, WI", False),
]  # fmt: skip


@pytest.mark.parametrize(
    "case", CASES, ids=[f"{c.title} @ {c.location} ~ {c.candidate_title}" for c in CASES]
)
def test_resolve(case: Case) -> None:
    # Posted the same day, the most a date can add, so the title has to hold up on its own.
    candidate = ats_job(case.candidate_title, case.candidate_location, posted_at=SEEN)
    result = resolve(
        alert(case.title, case.location, posted_at=SEEN), [candidate], threshold=THRESHOLD
    )
    assert (result.job is not None) == case.matches, result.reasons
    assert 0.0 <= result.confidence <= 1.0


def test_picks_the_right_level_among_siblings() -> None:
    board = [
        ats_job("Senior Software Engineer"),
        ats_job("Software Engineer, New Grad"),
        ats_job("Staff Software Engineer"),
        ats_job("Software Engineer Intern"),
    ]
    result = resolve(alert("Software Engineer I"), board, threshold=THRESHOLD)
    assert result.job is not None
    assert result.job.title == "Software Engineer, New Grad"


def test_picks_the_right_numbered_grade_among_siblings() -> None:
    board = [ats_job(f"Full-stack Engineer {grade}", "Richmond, VA") for grade in (4, 5)]
    result = resolve(alert("Full Stack Engineer 5", "Richmond, VA"), board, threshold=THRESHOLD)
    assert result.job is not None
    assert result.job.title == "Full-stack Engineer 5"


def test_picks_the_right_city_among_siblings() -> None:
    board = [ats_job("Software Engineer", city) for city in ("Austin, TX", "Seattle, WA")]
    result = resolve(alert("Software Engineer", "Seattle, WA"), board, threshold=THRESHOLD)
    assert result.job is not None
    assert result.job.location == "Seattle, WA"


def test_same_title_in_two_cities_without_a_location_is_ambiguous() -> None:
    board = [ats_job("Software Engineer", city) for city in ("Austin, TX", "Seattle, WA")]
    result = resolve(alert("Software Engineer", None), board, threshold=THRESHOLD)
    assert result.job is None
    assert any("ambiguous" in reason for reason in result.reasons)


def test_one_role_listed_per_country_resolves_to_the_us_one() -> None:
    board = [
        ats_job("Software Engineer II, Backend", place) for place in ("Remote Canada", "Remote US")
    ]
    result = resolve(
        alert("Software Engineer II, Backend", "Richmond, Virginia, United States"),
        board,
        threshold=THRESHOLD,
    )
    assert result.job is not None
    assert result.job.location == "Remote US"


def test_ats_id_is_decisive() -> None:
    job = ats_job("Totally Different Title", "Mars", job_id="4012345007")
    result = resolve(
        alert("Software Engineer", ats_provider=AtsProvider.GREENHOUSE, ats_job_id="4012345007"),
        [ats_job("Software Engineer"), job],
        threshold=THRESHOLD,
    )
    assert (result.job, result.confidence) == (job, 1.0)


def test_recency_breaks_a_tie_toward_the_fresh_posting() -> None:
    stale = ats_job("Software Engineer", job_id="old", posted_at=SEEN - timedelta(days=200))
    fresh = ats_job("Software Engineer", job_id="new", posted_at=SEEN - timedelta(days=1))
    result = resolve(alert("Software Engineer", posted_at=SEEN), [stale, fresh], threshold=0.5)
    assert result.job is fresh


def test_threshold_defaults_to_settings() -> None:
    result = resolve(alert("Software Engineer"), [ats_job("Software Engineer, Backend")])
    assert result.job is None
    assert any("below 0.82" in reason for reason in result.reasons)


def test_nothing_to_compare() -> None:
    assert resolve(alert("Software Engineer"), []).job is None


@pytest.mark.parametrize(
    ("a", "b", "low", "high"),
    [
        ("Software Engineer", "software engineer", 1.0, 1.0),
        ("Full-Stack Engineer", "Fullstack Engineer", 1.0, 1.0),
        ("Software Engineer (Remote, US)", "Software Engineer", 1.0, 1.0),
        ("Senior Software Engineer", "Software Engineer, New Grad", 0.0, 0.6),
        ("Software Engineer I", "Software Engineer", 0.9, 0.99),
        ("Full Stack Engineer 5", "Full-stack Engineer 4", 0.0, 0.6),
        # An abbreviation is a whole word, never the start of a longer one.
        ("Bar Manager", "Business Analyst Manager", 0.0, 0.6),
    ],
)
def test_title_similarity(a: str, b: str, low: float, high: float) -> None:
    score, _ = title_similarity(a, b)
    assert low <= score <= high


@pytest.mark.parametrize(
    ("a", "b"),
    [
        ("Senior Business Analyst", "Senior Business Analyst"),
        ("Sr. Business Analyst", "Senior Business Analyst"),
        ("Sr Business Analyst", "Senior Business Analyst"),
        ("Sr. BA", "Senior Business Analyst"),
        ("BSA II", "Business Systems Analyst II"),
        ("Sr. Associate, Business Analysis", "Senior Associate, Business Analysis"),
    ],
)
def test_the_same_title_written_another_way_costs_nothing(a: str, b: str) -> None:
    score, reasons = title_similarity(a, b)
    assert score == 1.0
    assert len(reasons) == 1


@pytest.mark.parametrize(
    ("title", "level"),
    [
        ("Sr Business Analyst", "senior"),
        ("Sr. Business Analyst", "senior"),
        ("Senior Associate Business Analyst", "senior"),
        ("Lead Business Analyst", "lead"),
        ("Principal Business Analyst", "principal"),
    ],
)
def test_level_words_are_read_off_any_title(title: str, level: str) -> None:
    _, reasons = title_similarity(title, "Business Analyst")
    assert reasons[1:] == [f"level only on one side: {level}"]


# "Associate" is a word of the job's name, never a level: an Associate Director is not a junior
# Director, and "Associate Scientist" must not be taken for "Scientist I".
@pytest.mark.parametrize(
    ("a", "b", "score"),
    [
        ("Research Associate II", "Research Associate I", 0.55),
        ("Associate Scientist II", "Associate Scientist I", 0.55),
        ("Senior Sales Associate", "Sales Associate", 0.85),
        ("Sr. Associate, Business Analysis", "Associate, Business Analysis", 0.85),
        ("Principal Associate, Data Science", "Associate, Data Science", 0.82),
        ("Associate Director, Product", "Director, Product", 0.7619),
        ("Associate Product Manager", "Product Manager", 0.75),
        ("Associate Vice President", "Vice President", 0.7368),
        ("Associate General Counsel", "General Counsel", 0.75),
        ("Associate Partner", "Partner", 0.5833),
        ("Associate Professor", "Professor", 0.6429),
        ("Senior Associate Director", "Senior Director", 0.6154),
        ("Associate Scientist", "Scientist I", 0.6029),
    ],
)
def test_associate_is_an_ordinary_word(a: str, b: str, score: float) -> None:
    assert title_similarity(a, b)[0] == pytest.approx(score, abs=1e-4)
    assert title_similarity(b, a)[0] == pytest.approx(score, abs=1e-4)


def test_picks_the_right_grade_of_associate_among_siblings() -> None:
    board = [ats_job(f"Research Associate {grade}", "Madison, WI") for grade in ("I", "II")]
    result = resolve(alert("Research Associate II", "Madison, WI"), board, threshold=THRESHOLD)
    assert result.job is not None
    assert result.job.title == "Research Associate II"


# A PM manages a product, a program or a project, and the letters don't say which.
@pytest.mark.parametrize("manager", ["Project", "Product"])
def test_pm_is_not_spelled_out(manager: str) -> None:
    score, _ = title_similarity("Senior PM, Payments", f"Senior {manager} Manager, Payments")
    assert score == pytest.approx(0.3143, abs=1e-4)


@pytest.mark.parametrize(
    ("a", "wa", "b", "wb", "expected"),
    [
        ("San Francisco, CA", Workplace.UNKNOWN, "San Francisco, California, USA",
         Workplace.UNKNOWN, 1.0),
        ("Remote", Workplace.REMOTE, None, Workplace.REMOTE, 1.0),
        (None, Workplace.UNKNOWN, "Boston, MA", Workplace.UNKNOWN, 0.7),
        ("New York, NY or Remote", Workplace.UNKNOWN, "Remote - US", Workplace.UNKNOWN, 1.0),
        ("Boston, MA", Workplace.UNKNOWN, "Austin, TX", Workplace.UNKNOWN, 0.0),
        ("California", Workplace.UNKNOWN, "San Jose, CA", Workplace.UNKNOWN, 0.85),
        ("Remote", Workplace.REMOTE, "Chicago, IL", Workplace.ONSITE, 0.4),
        ("Richmond, VA", Workplace.UNKNOWN, "VA - Richmond", Workplace.UNKNOWN, 1.0),
        ("Greater Richmond Region", Workplace.UNKNOWN, "Richmond, VA", Workplace.UNKNOWN, 1.0),
        ("Richmond, VA 23219", Workplace.UNKNOWN, "US-VA-Richmond", Workplace.UNKNOWN, 1.0),
        ("Washington, DC", Workplace.UNKNOWN, "Washington, D.C.", Workplace.UNKNOWN, 1.0),
        # Job sites show a remote role in the reader's own city.
        ("Richmond, Virginia, United States", Workplace.UNKNOWN, "Remote US", Workplace.UNKNOWN,
         0.5),
        ("Richmond, Virginia, United States", Workplace.UNKNOWN, "Remote Canada",
         Workplace.UNKNOWN, 0.0),
        ("United States", Workplace.REMOTE, "Remote - Canada", Workplace.UNKNOWN, 0.0),
    ],
)  # fmt: skip
def test_location_agreement(
    a: str | None, wa: Workplace, b: str | None, wb: Workplace, expected: float
) -> None:
    assert location_agreement(a, wa, b, wb)[0] == expected


def test_countries_knows_foreign_cities_without_a_country() -> None:
    assert countries("London", Workplace.UNKNOWN) == {"united kingdom"}
    assert countries("Cambridge, MA", Workplace.UNKNOWN) == {"us"}
    assert countries("Vancouver", Workplace.UNKNOWN) == {None}
    assert countries("GB-LND-London", Workplace.UNKNOWN) == {"united kingdom"}
    assert countries("Toronto, ON", Workplace.UNKNOWN) == {"canada"}
    assert countries("Austin, IN", Workplace.UNKNOWN) == {"us"}
    assert countries("Remote - UK", Workplace.UNKNOWN) == {"united kingdom"}


@pytest.mark.parametrize(
    ("location", "expected"),
    [
        ("Columbus, OH, ON-SITE", {"us"}),
        ("Portland, OR, ON", {"us"}),
        ("Mexico, MO", {"us"}),
        ("Poland, OH", {"us"}),
        ("Toronto, ON", {"canada"}),
        ("London, ON", {"canada"}),
        ("IN-TN-Chennai", {"india"}),
        ("AU-WA-Perth", {"australia"}),
    ],
)
def test_countries_lets_a_us_state_win_over_a_province_or_country_word(
    location: str, expected: set[str | None]
) -> None:
    assert countries(location, Workplace.UNKNOWN) == expected


def test_countries_keeps_the_us_when_a_state_sits_beside_a_foreign_country() -> None:
    assert "us" in countries("London, UK, Austin, TX", Workplace.UNKNOWN)


def test_countries_office_list_is_abroad_only_when_every_part_is() -> None:
    assert countries("London, San Francisco", Workplace.UNKNOWN) == {None}
    assert countries("London, Berlin", Workplace.UNKNOWN) == {"united kingdom", "germany"}
    assert countries("London, Dublin", Workplace.UNKNOWN) == {None}
    assert countries("Bengaluru, Karnataka", Workplace.UNKNOWN) == {"india"}


@pytest.mark.parametrize(
    ("location", "expected"),
    [
        ("Seattle, ON-SITE", {None}),
        ("San Francisco, ON SITE", {None}),
        ("Columbus, OH, ON-SITE", {"us"}),
        ("Toronto, ON", {"canada"}),
        ("Toronto, ON, Canada", {"canada"}),
        ("London, ON", {"canada"}),
        ("Toronto, ON M5V 2T6", {"canada"}),
        ("Toronto, ON - Remote", {"canada"}),
        ("Toronto, ON (Hybrid)", {"canada"}),
        ("Toronto, ON - Hybrid", {"canada"}),
    ],
)
def test_countries_on_site_is_not_a_province(location: str, expected: set[str | None]) -> None:
    assert countries(location, Workplace.UNKNOWN) == expected


@pytest.mark.parametrize(
    ("location", "expected"),
    [
        ("Toronto, ON \u2013 Remote", {"canada"}),
        ("Toronto, ON \u2014 Remote", {"canada"}),
        ("Toronto, ON-Remote", {"canada"}),
        ("Toronto, ON Remote", {"canada"}),
        ("Toronto, ON M5V", {"canada"}),
        ("Toronto, ON, CA", {"canada"}),
        ("Vancouver, BC, CA", {"canada"}),
        ("London, ON, CA", {"canada"}),
        ("Kitchener, ON, CA - Remote", {"canada"}),
        ("Toronto, ON, CA Remote", {"canada"}),
        ("Toronto, ON, CAN", {"canada"}),
        ("Toronto, ON-Hybrid", {"canada"}),
        ("Toronto, ON Hybrid", {"canada"}),
        ("FR-75-Paris", {"france"}),
        ("JP-13-Tokyo", {"japan"}),
        ("IE-D-Dublin", {"ireland"}),
        ("GR-I-Athens", {"greece"}),
        ("UY-MO-Montevideo", {"uruguay"}),
        ("PL-14-Warsaw", {"poland"}),
        ("CZ-10-Prague", {"czech republic"}),
        ("TR-34-Istanbul", {"turkey"}),
        ("LT-VL-Vilnius", {"lithuania"}),
    ],
)
def test_countries_canadian_and_workday_forms_abroad(
    location: str, expected: set[str | None]
) -> None:
    assert countries(location, Workplace.ONSITE) == expected


@pytest.mark.parametrize(
    ("location", "expected"),
    [
        ("Seattle, ON - SITE", {None}),
        ("Seattle, ON \u2013 SITE", {None}),
        ("Seattle, ON \u2014 SITE", {None}),
        ("Ontario, CA", {"us"}),
        ("Ontario, CA, US", {"us"}),
        ("San Diego, CA", {"us"}),
        ("Remote - CA", {"us"}),
        ("US-CA-San Jose", {"us"}),
        ("US-MO-Kansas City", {"us"}),
        ("NY-NYC-New York", {"us"}),
        ("CA-123-San Diego", {"us"}),
        ("IN-5-Indianapolis", {"us"}),
        ("IL-1-Chicago", {"us"}),
        ("Toronto, ON / Remote", {None, "canada"}),
    ],
)
def test_countries_us_or_unsure_forms_are_kept(location: str, expected: set[str | None]) -> None:
    assert countries(location, Workplace.ONSITE) == expected


@pytest.mark.parametrize(
    ("location", "expected"),
    [
        ("Seattle, ON Hybrid", {None}),
        ("Seattle, ON-Hybrid", {None}),
        ("Seattle, ON Remote", {None}),
        ("Seattle, ON-Remote", {None}),
        ("Seattle, ON", {None}),
        ("Austin, ON Hybrid", {None}),
        ("Kingston, ON", {"canada"}),
    ],
)
def test_countries_us_city_beats_bare_province(location: str, expected: set[str | None]) -> None:
    assert countries(location, Workplace.ONSITE) == expected


def test_a_us_city_with_a_bare_province_agrees_with_its_us_listing() -> None:
    seattle_on = ("Seattle, ON Hybrid", Workplace.ONSITE)
    assert location_agreement("Seattle, WA", Workplace.UNKNOWN, *seattle_on)[0] == 1.0
    assert same_city("Seattle, WA", Workplace.UNKNOWN, *seattle_on)
    assert (
        location_agreement("Seattle, WA", Workplace.UNKNOWN, "London, ON", Workplace.ONSITE)[0]
        == 0.0
    )


def test_countries_city_is_the_one_beside_the_us_state() -> None:
    office_list = "London, UK, Austin, TX"
    assert "us" in countries(office_list, Workplace.UNKNOWN)
    assert (
        location_agreement("Austin, TX", Workplace.UNKNOWN, office_list, Workplace.UNKNOWN)[0]
        == 1.0
    )


@pytest.mark.parametrize(
    ("location", "preferred"),
    [
        ("US-VA-Richmond-Innsbrook", "Richmond, VA"),
        ("Richmond (Innsbrook), VA", "Richmond, VA"),
        ("San Francisco (HQ), CA", "San Francisco, CA"),
        ("US-CA-San Francisco-Downtown", "San Francisco, CA"),
        ("New York (Manhattan), NY", "New York, NY"),
    ],
)
def test_location_agreement_keeps_the_first_city_before_a_qualifier(
    location: str, preferred: str
) -> None:
    assert location_agreement(preferred, Workplace.UNKNOWN, location, Workplace.UNKNOWN)[0] == 1.0


@pytest.mark.parametrize(
    ("location", "expected"),
    [
        ("Dublin", {None}),
        ("Melbourne", {None}),
        ("Vienna", {None}),
        ("Paris", {None}),
        ("Dublin, OH", {"us"}),
        ("Melbourne, FL", {"us"}),
        ("Dublin, Ireland", {"ireland"}),
        ("Melbourne, Australia", {"australia"}),
        ("Vienna, Austria", {"austria"}),
        ("Paris, France", {"france"}),
        ("London", {"united kingdom"}),
    ],
)
def test_countries_town_shared_with_a_us_town_needs_a_country_word(
    location: str, expected: set[str | None]
) -> None:
    assert countries(location, Workplace.UNKNOWN) == expected


def test_countries_fallback_names_every_country() -> None:
    assert countries("London, Berlin", Workplace.UNKNOWN) == {"united kingdom", "germany"}


def seen(title: str, apply_url: str) -> Any:
    return posting(title=title, location=None, source=JobSource.LINKEDIN, apply_url=apply_url)


def test_same_page_with_another_job_in_its_query_is_not_the_same_url() -> None:
    # Some boards serve every job from one path and name it in the query.
    page = "https://jobs.acme.example/careersection/ex/jobdetail.ftl"
    jobs = [
        ats_job("Pilot", apply_url=f"{page}?job=101&lang=en"),
        ats_job("Buyer", apply_url=f"{page}?job=102&lang=en"),
    ]
    found = resolve(seen("Buyer", f"{page}?job=102"), jobs, threshold=THRESHOLD)
    assert found.job is jobs[1]
    assert found.reasons == ("same apply URL",)

    other = resolve(seen("Welder", f"{page}?job=999"), jobs, threshold=THRESHOLD)
    assert other.job is None


@pytest.mark.parametrize("query", ["", "?lang=en", "?utm_source=x"])
def test_a_page_address_that_names_no_job_is_not_any_job_on_it(query: str) -> None:
    page = "https://jobs.acme.example/careersection/ex/jobdetail.ftl"
    jobs = [
        ats_job("Pilot", apply_url=f"{page}?job=101&lang=en"),
        ats_job("Buyer", apply_url=f"{page}?job=102&lang=en"),
    ]
    found = resolve(seen("Welder", f"{page}{query}"), jobs, threshold=THRESHOLD)
    assert found.job is None
    assert "same apply URL" not in found.reasons


def test_a_custom_careers_page_without_its_job_number_is_not_a_job() -> None:
    page = "https://careers.acme.example/openings"
    jobs = [
        ats_job("Pilot", apply_url=f"{page}?gh_jid=7"),
        ats_job("Buyer", apply_url=f"{page}?gh_jid=8"),
    ]
    assert resolve(seen("Welder", page), jobs, threshold=THRESHOLD).job is None
    found = resolve(seen("Purchaser", f"{page}?gh_jid=8&utm_source=x"), jobs, threshold=THRESHOLD)
    assert found.job is jobs[1]


def test_a_job_named_in_the_path_needs_no_job_parameter() -> None:
    page = "https://careers.acme.example/positions"
    jobs = [
        ats_job("Pilot", apply_url=f"{page}/7/?gh_jid=7"),
        ats_job("Buyer", apply_url=f"{page}/8/?gh_jid=8"),
    ]
    found = resolve(seen("Purchaser", f"{page}/8"), jobs, threshold=THRESHOLD)
    assert found.job is jobs[1]
    assert found.reasons == ("same apply URL",)


def test_tracking_parameters_do_not_make_a_url_different() -> None:
    job = ats_job("Pilot", apply_url="https://boards.greenhouse.io/acme/jobs/7?gh_src=abc")
    tracked = seen("Aviator", "https://boards.greenhouse.io/acme/jobs/7?utm_source=x")
    assert resolve(tracked, [job], threshold=THRESHOLD).job is job
    bare = seen("Aviator", "https://boards.greenhouse.io/acme/jobs/7/")
    assert resolve(bare, [job], threshold=THRESHOLD).job is job


def test_a_job_is_found_by_any_address_it_answers_at() -> None:
    page = "https://jobs.acme.example/careersection/ex/jobdetail.ftl"
    job = ats_job(
        "Pilot", apply_url=f"{page}?job=R7&lang=en", other_urls=(f"{page}?job=101&lang=en",)
    )
    found = resolve(seen("Aviator", f"{page}?job=101"), [job], threshold=THRESHOLD)
    assert found.job is job
