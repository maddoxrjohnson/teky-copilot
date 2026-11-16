from datetime import date
from pathlib import Path

import pytest

from teky.apply.profile import Profile, ProfileError, load_profile, major_of, resolve_education
from teky.config import REPO_ROOT
from teky.preferences import load_preferences
from teky.resume.models import MasterResume, load_master
from tests.resume.canned import EXPERIENCED

MINIMAL = """\
legal_name: {first: Sam, last: Lee}
email: sam@example.com
phone: "555-0100"
address: {city: Austin, state: TX}
work_authorization:
  authorized_us: true
  needs_sponsorship_now: false
  needs_sponsorship_future: true
"""


def test_the_example_file_loads() -> None:
    profile = load_profile(REPO_ROOT / "profile.example.yaml")
    assert profile.full_name == "Jordan Rivera"
    assert profile.eeo.veteran == "not_veteran"
    assert profile.eeo.gender == "decline"
    assert profile.answer_bank


def test_the_experienced_fixture_loads() -> None:
    profile = load_profile(EXPERIENCED / "profile.yaml")
    master = load_master(EXPERIENCED / "master.yaml")
    prefs = load_preferences(EXPERIENCED / "prefs.yaml")
    assert profile.full_name == master.contact.name == "Morgan Ellis"
    assert [job.org for job in master.experience] == [
        "Northfield Health Systems",
        "Calder Logistics Group",
        "Pinecrest Mutual Insurance",
    ]
    assert not master.projects
    assert "Senior Business Analyst" in prefs.titles


def test_eeo_answers_default_to_declining(tmp_path: Path) -> None:
    path = tmp_path / "profile.yaml"
    path.write_text(MINIMAL)
    eeo = load_profile(path).eeo
    assert {eeo.gender, eeo.race, eeo.hispanic_latino, eeo.veteran, eeo.disability} == {"decline"}
    assert not eeo.model_fields_set


def test_education_comes_from_the_resume_when_left_out(
    tmp_path: Path, master: MasterResume
) -> None:
    path = tmp_path / "profile.yaml"
    path.write_text(MINIMAL)
    education = resolve_education(load_profile(path), master)
    assert education is not None
    assert education.school == "Northfield State University"
    assert education.gpa == "3.78/4.00"
    assert education.graduation == date(2026, 5, 1)
    assert education.major == "Computer Science"


@pytest.mark.parametrize(
    "end", ["Expected May 2027", "May. 2027 (expected)", "Anticipated: May 2027"]
)
def test_an_expected_graduation_on_the_resume_still_counts(
    tmp_path: Path, master: MasterResume, end: str
) -> None:
    path = tmp_path / "profile.yaml"
    path.write_text(MINIMAL)
    first = master.education[0].model_copy(
        update={"end": end, "degree": "Bachelor of Science in Computer Science"}
    )
    education = resolve_education(
        load_profile(path), master.model_copy(update={"education": [first]})
    )
    assert education is not None
    assert education.graduation == date(2027, 5, 1)
    assert education.major == "Computer Science"


def test_the_profiles_own_education_wins(profile: Profile, master: MasterResume) -> None:
    assert resolve_education(profile, master) == profile.education


def test_a_missing_file_says_where_to_start(tmp_path: Path) -> None:
    with pytest.raises(ProfileError, match=r"copy profile\.example\.yaml"):
        load_profile(tmp_path / "profile.yaml")


@pytest.mark.parametrize(
    "extra",
    [
        "salary_expectation: {min: 150000, max: 100000}\n",
        "eeo: {gender: robot}\n",
        "eeo: {disability: yes}\n",
        "answer_bank: [{patterns: [], answer: x}]\n",
        "nickname: Sammy\n",
    ],
)
def test_invalid_files_are_rejected(tmp_path: Path, extra: str) -> None:
    path = tmp_path / "profile.yaml"
    path.write_text(MINIMAL + extra)
    with pytest.raises(ProfileError, match="is invalid"):
        load_profile(path)


def test_a_file_that_is_not_utf8_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "profile.yaml"
    path.write_bytes("legal_name:\n  first: André\n".encode("latin-1"))
    with pytest.raises(ProfileError):
        load_profile(path)


def test_a_degree_still_underway_has_no_graduation_date(
    tmp_path: Path, master: MasterResume
) -> None:
    path = tmp_path / "profile.yaml"
    path.write_text(MINIMAL)
    first = master.education[0].model_copy(update={"end": "Aug 2023 - Present"})
    education = resolve_education(
        load_profile(path), master.model_copy(update={"education": [first]})
    )
    assert education is not None
    assert education.graduation is None


@pytest.mark.parametrize(
    "degree",
    [
        "Bachelor of Arts in Economics with a minor in Statistics",
        "BS in Economics; Minor in Math",
        "B.S. in Economics | Minor: Business",
        "BS in Economics (Honors)",
        "B.S. in Economics, Minor in Mathematics",
        "BS in Economics - Minor in Math",
        "BS in Economics/Minor in Math",
    ],
)
def test_the_major_leaves_out_a_minor_or_honors(degree: str) -> None:
    assert major_of(degree) == "Economics"
