import json
from datetime import date

from teky.apply.answers import deterministic_answer
from teky.apply.entries import (
    _BA,
    _BS,
    _MA,
    _MS,
    degree_aliases,
    degree_option,
    earliest_month,
    employer_key,
    entry_answer,
    entry_of,
    is_current_employer,
    jobs,
    month_index,
    months_held,
    school_name_entry,
    school_start_part,
    schools,
    start_on_record,
    wanted,
)
from teky.apply.form import FieldKind, FormField
from teky.apply.profile import Language, Profile, WorkPeriod
from teky.apply.sheet import Answer, Unanswered, pick_option
from teky.resume.models import MasterResume
from tests.apply.mock_ats import CAPTURES


def field(
    label: str,
    section: str,
    kind: FieldKind = "text",
    options: list[str] | None = None,
    *,
    required: bool = False,
) -> FormField:
    return FormField(
        key=f"#{section}-{label}",
        label=label,
        kind=kind,
        options=options or [],
        section=section,
        required=required,
    )


def value(f: FormField, profile: Profile, master: MasterResume) -> object:
    found = entry_answer(f, profile, master)
    assert isinstance(found, Answer), found
    return found.value


def test_each_work_experience_is_the_job_of_its_number(
    profile: Profile, master: MasterResume
) -> None:
    first, third = "Work Experience 1", "Work Experience 3"
    assert (
        value(field("Job Title", first), profile, master) == "Software Engineering Intern, Platform"
    )
    assert value(field("Company", first), profile, master) == "Cobalt Labs"
    assert value(field("From", first, "date"), profile, master) == "2025-05"
    assert value(field("To", first, "date"), profile, master) == "2025-08"
    current = field("I currently work here", first, "checkbox", ["I currently work here"])
    assert value(current, profile, master) == []
    assert value(field("Company", third), profile, master) == (
        "Northfield State University, Systems Lab"
    )
    description = value(field("Role Description", first, "textarea"), profile, master)
    assert isinstance(description, str)
    assert description.startswith("• ")
    # An entry past the resume's jobs, one the site added itself, is for a person: no other
    # rule's guess, like the home address for its Location, goes in it.
    fourth = entry_answer(field("Location", "Work Experience 4"), profile, master)
    assert isinstance(fourth, Unanswered)


def test_a_job_held_twice_is_two_entries(profile: Profile, master: MasterResume) -> None:
    # A summer internship returned to, as many students do.
    split = profile.model_copy(
        update={
            "work_history": [
                WorkPeriod(entry="cobalt", start=date(2025, 5, 1), end=date(2025, 8, 1)),
                WorkPeriod(entry="cobalt", start=date(2026, 5, 1), end=None),
            ]
        }
    )
    assert [(j.org, j.start, j.current) for j in jobs(split, master)] == [
        ("Cobalt Labs", date(2025, 5, 1), False),
        ("Cobalt Labs", date(2026, 5, 1), True),
    ]
    second = "Work Experience 2"
    current = field("I currently work here", second, "checkbox", ["I currently work here"])
    assert value(current, split, master) == ["I currently work here"]
    # IBM asks with a Yes/No dropdown.
    asked = field("Is current position?", second, "combobox", ["Yes", "No"])
    assert value(asked, split, master) == "Yes"
    assert (
        value(
            field("Is current position?", "Work Experience 1", "combobox", ["Yes", "No"]),
            split,
            master,
        )
        == "No"
    )
    assert isinstance(entry_answer(field("To", second, "date"), split, master), Unanswered)
    assert wanted(split, master)["Work Experience"] == 2


def test_education_degree_takes_the_or_equivalent_level(
    profile: Profile, master: MasterResume
) -> None:
    capture = CAPTURES / "workday-degree-or-equivalent" / "fields.json"
    options = json.loads(capture.read_text())["fields"][0]["options"]
    degree = field("Degree", "Education 1", "combobox", options)
    assert value(degree, profile, master) == "Bachelors Degree or Equivalent"
    first = master.education[0].model_copy(update={"degree": "M.S. in Data Science"})
    masters = master.model_copy(update={"education": [first, *master.education[1:]]})
    assert value(degree, profile, masters) == "Masters Degree or Equivalent"


def test_a_degree_search_box_carries_the_level_spellings(
    profile: Profile, master: MasterResume
) -> None:
    # A box that lists nothing until typed into may know the degree only by its level.
    box = entry_answer(field("Degree", "Education 1", "combobox"), profile, master)
    assert isinstance(box, Answer)
    assert not box.exact_name
    assert box.aliases
    assert box.value not in box.aliases
    assert set(box.aliases) <= set(degree_aliases(master.education[0].degree))


def _with_degree(master: MasterResume, degree: str) -> MasterResume:
    first = master.education[0].model_copy(update={"degree": degree})
    return master.model_copy(update={"education": [first, *master.education[1:]]})


def test_a_ba_or_ma_is_never_taken_for_a_science_degree(
    profile: Profile, master: MasterResume
) -> None:
    options = [
        "Bachelor of Arts",
        "Bachelor of Science",
        "Bachelor's Degree",
        "Master of Arts",
        "Master of Science",
        "Master's Degree",
    ]
    degree = field("Degree", "Education 1", "combobox", options)
    for mine, level, science in (
        ("B.A. in English", "Bachelor's Degree", ("Bachelor of Science", "BS")),
        ("M.A. in History", "Master's Degree", ("Master of Science", "MS")),
    ):
        assert degree_option(options, mine) == level
        taken = value(degree, profile, _with_degree(master, mine))
        assert taken == level
        assert taken not in science


def test_a_ba_never_takes_bs(profile: Profile, master: MasterResume) -> None:
    ba = _with_degree(master, "B.A. in English")
    both = field("Degree", "Education 1", "combobox", ["BA", "BS", "Bachelor's Degree"])
    assert value(both, profile, ba) == "Bachelor's Degree"
    short = field("Degree", "Education 1", "combobox", ["BA", "BS"])
    assert value(short, profile, ba) == "BA"
    assert degree_option(["BS"], "B.A. in English") is None


def test_an_applied_science_or_social_work_degree_takes_no_arts_or_science_spelling(
    profile: Profile, master: MasterResume
) -> None:
    cases = [
        ("B.A.Sc. in Mechanical Engineering", ["Bachelor of Arts", "Bachelor of Science"]),
        ("B.A.S. in Applied Science", ["BA", "BS"]),
        ("M.A.Sc. in Civil Engineering", ["Master of Arts", "Master of Science"]),
        ("B.S.W. in Social Work", ["Bachelor of Arts", "Bachelor of Science"]),
        ("M.S.W.", ["MA", "MS"]),
    ]
    for degree, options in cases:
        assert not set(degree_aliases(degree)) & {*_BA, *_BS, *_MA, *_MS}, degree
        assert degree_option(options, degree) is None, degree
        found = entry_answer(
            field("Degree", "Education 1", "combobox", options),
            profile,
            _with_degree(master, degree),
        )
        assert isinstance(found, Answer), found
        assert pick_option(options, [found.value, *found.aliases]) is None, degree


def test_education_takes_the_degree_options_the_form_offers(
    profile: Profile, master: MasterResume
) -> None:
    edu = "Education 1"
    degree = field("Degree", edu, "combobox", ["High School Diploma", "Bachelor's Degree"])
    assert value(degree, profile, master) == "Bachelor's Degree"
    assert value(field("Field of Study", edu), profile, master) == "Computer Science"
    assert value(field("School or University", edu), profile, master) == (
        "Northfield State University"
    )
    assert value(field("To (Actual or Expected)", edu, "date"), profile, master) == "2026-05"


def test_a_gpa_given_only_where_required(profile: Profile, master: MasterResume) -> None:
    assert profile.education is not None
    shy = profile.model_copy(
        update={"education": profile.education.model_copy(update={"gpa_only_when_required": True})}
    )
    optional = field("Overall Result (GPA)", "Education 1")
    assert isinstance(entry_answer(optional, shy, master), Unanswered)
    required = field("Overall Result (GPA)", "Education 1", required=True)
    assert value(required, shy, master) == "3.78"
    assert [s.gpa for s in schools(shy, master)] == ["3.78"]


def test_a_native_language_takes_the_highest_level(profile: Profile, master: MasterResume) -> None:
    speaker = profile.model_copy(update={"languages": [Language(name="English", native=True)]})
    lang = "Languages 1"
    name = field("Language", lang, "combobox", ["English", "French", "Spanish"])
    assert value(name, speaker, master) == "English"
    fluent = field("I am fluent in this language.", lang, "checkbox", ["I am fluent"])
    assert value(fluent, speaker, master) == ["I am fluent"]
    reading = field(
        "Reading", lang, "combobox", ["1 - Beginner", "3 - Advanced", "5 - Native or Bilingual"]
    )
    assert value(reading, speaker, master) == "5 - Native or Bilingual"
    assert wanted(speaker, master)["Languages"] == 1


def test_skills_are_the_resumes(profile: Profile, master: MasterResume) -> None:
    box = FormField(key="#skills", label="Type to Add Skills", kind="combobox")
    found = value(box, profile, master)
    assert isinstance(found, list)
    assert "Python" in found
    assert len(found) == len(set(found))


def test_an_entry_is_known_by_its_heading_or_its_key() -> None:
    by_heading = FormField(key="#x", label="Job Title", kind="text", section="Work Experience 2")
    by_key = FormField(key="#workExperience-3--jobTitle", label="Job Title", kind="text")
    plain = FormField(key="#city", label="City", kind="text", section="Address")
    assert entry_of(by_heading) == ("work", 2)
    assert entry_of(by_key) == ("work", 3)
    assert entry_of(plain) is None


def test_greenhouses_education_keys_are_education_one() -> None:
    f = FormField(
        key="#start-year--0", label="Start date year", kind="text", section="Apply for this job"
    )
    assert entry_of(f) == ("education", 1)
    school = FormField(key="#school--0", label="School", kind="combobox")
    assert entry_of(school) == ("education", 1)
    assert entry_of(FormField(key="#school--1", label="School", kind="combobox")) == (
        "education",
        2,
    )
    assert entry_of(FormField(key="#start-year", label="Start year", kind="text")) is None


def test_greenhouses_employment_keys_are_work_one(profile: Profile, master: MasterResume) -> None:
    def gh(key: str, label: str, kind: FieldKind = "text") -> FormField:
        return FormField(key=key, label=label, kind=kind, section="Apply for this job")

    assert entry_of(gh("#start-date-year-0", "Start date year")) == ("work", 1)
    assert entry_of(gh("#company-name-1", "Company name")) == ("work", 2)
    assert entry_of(gh("#current-role-0_1", "Current role", "checkbox")) == ("work", 1)
    assert entry_of(gh("#title", "Title")) is None
    assert entry_of(gh("#start-date-year", "Start date year")) is None

    # The availability date must not leak into a job's dates.
    available = profile.model_copy(update={"earliest_start": date(2026, 6, 1)})
    first = jobs(available, master)[0]
    month = gh("#start-date-month-0", "Start date month", "combobox")
    assert value(month, available, master) == "May"
    assert value(gh("#start-date-year-0", "Start date year"), available, master) == "2025"
    assert value(gh("#end-date-year-0", "End date year"), available, master) == "2025"
    end_month = gh("#end-date-month-0", "End date month", "combobox")
    assert value(end_month, available, master) == "August"
    assert (
        value(gh("#company-name-0", "Company name"), available, master)
        == first.org
        == ("Cobalt Labs")
    )
    assert value(gh("#title-0", "Title"), available, master) == first.role


def test_greenhouses_year_and_month_boxes_get_just_the_year_or_month(
    profile: Profile, master: MasterResume
) -> None:
    def gh(key: str, label: str, kind: FieldKind = "text") -> FormField:
        return FormField(key=key, label=label, kind=kind, section="Apply for this job")

    assert value(gh("#start-year--0", "Start date year"), profile, master) == "2022"
    assert value(gh("#end-year--0", "End date year"), profile, master) == "2026"
    assert value(gh("#end-month--0", "End date month", "combobox"), profile, master) == "May"
    numbered = gh("#end-month--0", "End date month", "combobox")
    numbered = numbered.model_copy(update={"options": ["1", "2", "3", "4", "5", "6"]})
    assert value(numbered, profile, master) == "5"
    school = gh("#school--0", "School", "combobox")
    assert value(school, profile, master) == "Northfield State University"


def test_a_forms_only_start_date_fills_the_schools_start(
    profile: Profile, master: MasterResume
) -> None:
    def gh(key: str, label: str, kind: FieldKind = "text") -> FormField:
        return FormField(key=key, label=label, kind=kind, section="Apply for this job")

    def with_dates(start: str | None, form_start: str | None) -> MasterResume:
        first = master.education[0].model_copy(update={"start": start, "form_start": form_start})
        return master.model_copy(update={"education": [first, *master.education[1:]]})

    mine = profile.model_copy(update={"education": None})
    month = gh("#start-month--0", "Start date month", "combobox")
    year = gh("#start-year--0", "Start date year")

    form_only = with_dates(None, "Aug 2023")
    assert value(month, mine, form_only) == "August"
    assert value(year, mine, form_only) == "2023"

    neither = entry_answer(year, mine, with_dates(None, None))
    assert isinstance(neither, Unanswered)
    assert neither.reason.startswith("nothing on record for school 1 on the resume")

    both = with_dates("Sep 2021", "Aug 2023")
    assert value(month, mine, both) == "September"
    assert value(year, mine, both) == "2021"

    # A printed start forms can't read, like "Fall 2021", leaves the boxes to the forms-only one.
    vague = with_dates("Fall 2021", "Aug 2021")
    assert value(month, mine, vague) == "August"
    assert value(year, mine, vague) == "2021"


def test_which_part_of_a_schools_start_a_field_asks_for() -> None:
    def gh(key: str, label: str) -> FormField:
        return FormField(key=key, label=label, kind="text", section="Apply for this job")

    assert school_start_part(gh("#start-month--0", "Start date month")) == (1, "month")
    assert school_start_part(gh("#start-year--1", "Start date year")) == (2, "year")
    assert school_start_part(field("From", "Education 1", "date")) == (1, "date")
    assert school_start_part(field("First Year Attended", "Education 1")) == (1, "year")
    assert school_name_entry(gh("#school--1", "School")) == 2
    assert school_name_entry(field("School or University", "Education 1")) == 1
    assert school_name_entry(gh("#start-year--0", "Start date year")) is None
    assert school_name_entry(field("Company", "Work Experience 1")) is None
    for other in (
        gh("#end-year--0", "End date year"),
        gh("#school--0", "School"),
        field("From", "Work Experience 1", "date"),
        field("Start date", "Apply for this job"),
    ):
        assert school_start_part(other) is None


def test_a_start_on_record_needs_both_a_month_and_a_year() -> None:
    assert start_on_record({"month": "August", "year": "2023"}) == "Aug 2023"
    assert start_on_record({"month": "09", "year": " 2021 "}) == "Sep 2021"
    assert start_on_record({"date": "2023-08"}) == "Aug 2023"
    assert start_on_record({"date": "2023-08-15"}) == "Aug 2023"
    assert start_on_record({"date": "08/2023"}) == "Aug 2023"
    assert start_on_record({"date": "August 2023"}) == "Aug 2023"
    for half in (
        {"month": "August"},
        {"year": "2023"},
        {"date": "2023"},
        {"month": "Smarch", "year": "2023"},
        {"month": "13", "year": "2023"},
        {"month": "August", "year": "23"},
    ):
        assert start_on_record(half) is None


def test_school_other_names_come_from_the_profile(profile: Profile, master: MasterResume) -> None:
    assert profile.education is not None
    named = profile.model_copy(
        update={
            "education": profile.education.model_copy(
                update={
                    "school": "Lakemont Institute of Technology",
                    "other_names": ["Lakemont Tech", "Lakemont Institute of Technology"],
                }
            )
        }
    )
    first = schools(named, master)[0]
    assert first.other_names == ("Lakemont Institute of Technology", "Lakemont Tech")
    # No table in source: with no other names on the profile there are none.
    assert schools(profile, master)[0].other_names == ()
    school = field("School", "Education 1", "combobox", ["Abbott College", "Lakemont Tech"])
    found = entry_answer(school, named, master)
    assert isinstance(found, Answer)
    assert found.value == "Lakemont Tech"
    # A page-1 near name is never taken for the school.
    near = field("School", "Education 1", "combobox", ["Northfield State Universty"])
    typed = entry_answer(near, profile, master)
    assert isinstance(typed, Answer)
    assert typed.value == "Northfield State University"
    # Nor when it's filled.
    assert typed.exact_name
    searched = entry_answer(
        school.model_copy(update={"options": ["Abbott College"]}), named, master
    )
    assert isinstance(searched, Answer)
    assert searched.aliases == ["Lakemont Institute of Technology", "Lakemont Tech"]
    # A search box, a combobox with no list, carries them too: it's where they're typed.
    box = entry_answer(school.model_copy(update={"options": []}), named, master)
    assert isinstance(box, Answer)
    assert box.exact_name
    assert box.aliases == ["Lakemont Institute of Technology", "Lakemont Tech"]


def test_school_other_names_apply_only_to_the_matching_current_school(
    profile: Profile, master: MasterResume
) -> None:
    # The key only has to be the same school's name as the resume spells it, but for case and
    # punctuation.
    keyed = profile.model_copy(
        update={
            "school_other_names": {
                "northfield state university.": ["NSU", "Northfield State University", "NSU"]
            }
        }
    )
    assert schools(keyed, master)[0].other_names == ("NSU",)
    assert schools(keyed, master)[1:] == schools(profile, master)[1:]
    elsewhere = profile.model_copy(
        update={"school_other_names": {"Lakemont Institute of Technology": ["Lakemont Tech"]}}
    )
    assert schools(elsewhere, master)[0].other_names == ()
    # Never the second school, even keyed by its name.
    other = master.education[0].model_copy(update={"school": "Lakemont Institute of Technology"})
    two = master.model_copy(update={"education": [master.education[0], other]})
    later = profile.model_copy(
        update={"school_other_names": {"Lakemont Institute of Technology": ["Lakemont Tech"]}}
    )
    assert [s.other_names for s in schools(later, two)] == [(), ()]
    school = field("School", "Education 1", "combobox", ["Abbott College", "NSU"])
    found = entry_answer(school, keyed, master)
    assert isinstance(found, Answer)
    assert found.value == "NSU"
    similar = school.model_copy(update={"options": ["Abbott College", "NSU Online"]})
    typed = entry_answer(similar, keyed, master)
    assert isinstance(typed, Answer)
    assert typed.value == "Northfield State University"


def _school_named(
    profile: Profile, master: MasterResume, school: str, degree: str = "B.S. in Biology"
) -> tuple[Profile, MasterResume]:
    edu = master.education[0].model_copy(update={"school": school, "degree": degree})
    return (
        profile.model_copy(update={"education": None}),
        master.model_copy(update={"education": [edu]}),
    )


def test_a_school_written_with_its_business_school_is_also_the_university(
    profile: Profile, master: MasterResume
) -> None:
    mine, wexley = _school_named(profile, master, "University at Wexley, School of Business")
    mine = mine.model_copy(
        update={"school_other_names": {"University at Wexley, School of Business": ["SUNY Wexley"]}}
    )
    # The saved names first, then the university the business school is part of.
    assert schools(mine, wexley)[0].other_names == ("SUNY Wexley", "University at Wexley")
    school = field("School", "Education 1", "combobox", ["Abbott College"])
    typed = entry_answer(school, mine, wexley)
    assert isinstance(typed, Answer)
    assert typed.aliases == ["SUNY Wexley", "University at Wexley"]
    # The last part is the unit: what's before it, campus and all, is the university.
    for name, whole in [
        ("Lakemont University - College of Engineering", ("Lakemont University",)),
        (
            "University of Northfield, Westbrook, School of Business",
            ("University of Northfield, Westbrook",),
        ),
        # A named unit may follow a campus with no comma: "Northfield" alone is the system.
        ("University of Northfield, Westbrook Pike School of Business", ()),
        ("SUNY, College of Forestry", ()),
        ("University of Northfield, Westbrook", ()),
        ("Queen Anne, University of Lakemont", ()),
        ("Teachers College, Lakemont University", ()),
        ("Lakemont Business School", ()),
        # A system's own college is a school of its own, not the system.
        ("City University of New York, College of Staten Island", ()),
        ("State University of New York, College of Optometry", ()),
        ("University of California, College of the Law", ()),
        ("Lakemont State University System, College of Northfield", ()),
    ]:
        assert schools(*_school_named(profile, master, name))[0].other_names == whole, name


def test_a_major_with_its_concentration_takes_the_lists_field(
    profile: Profile, master: MasterResume
) -> None:
    degree = "Bachelor of Science in International Relations — Governance"
    mine, wexley = _school_named(profile, master, "Lakemont University", degree)
    rows = ["Governance", "International", "International Relations", "History"]
    discipline = field("Discipline", "Education 1", "combobox", rows)
    # The degree's field, not its concentration, though the list has both.
    assert value(discipline, mine, wexley) == "International Relations"
    # A list read only in part: typed after the major, as it's past the rows read.
    partial = entry_answer(discipline.model_copy(update={"options": ["Governance"]}), mine, wexley)
    assert isinstance(partial, Answer)
    assert partial.value == "International Relations — Governance"
    assert partial.aliases == ["International Relations"]
    assert not partial.exact_name
    # The field alone is only ever a row's whole name, never the start of another's.
    for rows in (
        ["Governance", "International Relations - Marketing", "History"],
        ["Governance", "International Relations HR", "History"],
    ):
        decoy = discipline.model_copy(update={"options": rows})
        assert value(decoy, mine, wexley) == "International Relations — Governance", rows
    # A box takes the major as the resume writes it.
    assert value(field("Major", "Education 1"), mine, wexley) == (
        "International Relations — Governance"
    )


def test_workdays_year_attended_stays_year_and_month(
    profile: Profile, master: MasterResume
) -> None:
    edu = "Education 1"
    assert value(field("First Year Attended", edu), profile, master) == "2022-08"
    assert value(field("Last Year Attended", edu), profile, master) == "2026-05"


def test_cvss_checkbox_named_for_its_entry_is_still_the_current_job_one(
    profile: Profile, master: MasterResume
) -> None:
    # CVS labels "I currently work here" with the entry's heading, in a section with no number.
    box = FormField(
        key='input[type=checkbox][name="currentlyWorkHere"]',
        label="Work Experience 1",
        kind="checkbox",
        options=["I currently work here"],
        section="Work Experience",
    )
    assert value(box, profile, master) == []


def test_a_long_list_read_only_in_part_still_takes_the_answer(
    profile: Profile, master: MasterResume
) -> None:
    # Only the first rows of CVS's Field of Study list are drawn when it's read.
    first_rows = ["Accounting", "AI", "Anesthesiology"]
    study = field("Field of Study", "Education 1", "combobox", first_rows)
    assert value(study, profile, master) == "Computer Science"


def test_an_attestation_that_mentions_skills_is_not_a_skills_box(
    profile: Profile, master: MasterResume
) -> None:
    saved = json.loads((CAPTURES / "greenhouse-attestation-skills" / "fields.json").read_text())
    row = next(f for f in saved["fields"] if f["key"] == "#question_38842965002")
    attestation = FormField(
        key=row["key"],
        label=row["label"],
        kind=row["kind"],
        required=row["required"],
        options=row["options"],
        section=row["section"],
    )
    assert entry_answer(attestation, profile, master) is None
    mapped = deterministic_answer(attestation, profile, master=master)
    assert not (isinstance(mapped, Answer) and isinstance(mapped.value, list))


def test_a_long_question_mentioning_skills_is_not_a_skills_box(
    profile: Profile, master: MasterResume
) -> None:
    label = "Please describe in a few sentences how your skills would help our team this year"
    assert entry_answer(field(label, "Questions", "text"), profile, master) is None


def test_a_skills_dropdown_with_matching_options_still_gets_skills(
    profile: Profile, master: MasterResume
) -> None:
    options = ["Python", "Go", "Rust"]
    dropdown = field("Skills", "Application", "combobox", options)
    assert isinstance(entry_answer(dropdown, profile, master), Answer)


def test_months_held_counts_inclusive_months_up_to_until() -> None:
    start = month_index(date(2026, 9, 1))
    held = list(months_held(start, month_index(date(2027, 5, 1)), month_index(date(2026, 11, 25))))
    assert len(held) == 3
    assert held[0] == start
    assert not months_held(10, 5, 20)
    assert not months_held(30, 40, 20)


def test_earliest_month_reads_the_first_month_that_carries_a_year() -> None:
    today = date(2026, 11, 30)
    assert earliest_month("Jun \u2013 Aug 2024, Jun", today) == month_index(date(2024, 8, 1))
    assert earliest_month("Jan 2023 \u2013 May 2024", today) == month_index(date(2023, 1, 1))
    assert earliest_month("Mar 2022", today) == month_index(date(2022, 3, 1))
    assert earliest_month("someday", today) is None


def _jobs_at(master: MasterResume, *spans: tuple[str, str, str]) -> MasterResume:
    held = [
        master.experience[0].model_copy(update={"org": org, "start": start, "end": end})
        for org, start, end in spans
    ]
    return master.model_copy(update={"experience": held})


def test_an_employer_is_its_name_less_any_legal_suffix() -> None:
    assert employer_key("Riverbend Health, Inc.") == "riverbend health"
    assert employer_key("Riverbend Health LLC") == "riverbend health"
    assert employer_key("Riverbend & Sons Co., Ltd.") == "riverbend and sons"
    assert employer_key("Riverbend Partners, L.P.") == "riverbend partners"
    assert employer_key("Incline Health") == "incline health"


def test_only_a_job_held_now_makes_a_current_employer(master: MasterResume) -> None:
    today = date(2026, 12, 12)
    held = _jobs_at(
        master,
        ("Riverbend Health, Inc.", "Jan 2024", "Present"),
        ("Lakeshore Foods", "May 2022", "Aug 2023"),
        ("Hilltop Labs", "Jun 2027", "Aug 2027"),
        ("Pinegrove Bank", "Mar 2025", "Jan 2027"),
    )

    assert is_current_employer("Riverbend Health", held, today)
    assert is_current_employer("Pinegrove Bank", held, today)
    # Ended, not yet started, or a name that is only close.
    assert not is_current_employer("Lakeshore Foods", held, today)
    assert not is_current_employer("Hilltop Labs", held, today)
    assert not is_current_employer("Riverbend", held, today)
    assert not is_current_employer("Riverbend Health Partners", held, today)
    assert not is_current_employer("Riverside Health", held, today)
    assert not is_current_employer("", held, today)
    assert not is_current_employer("Riverbend Health", None, today)


def test_a_job_with_no_name_is_no_employer(master: MasterResume) -> None:
    unnamed = _jobs_at(master, ("", "Jan 2024", "Present"))

    assert not is_current_employer("", unnamed, date(2026, 12, 12))
    assert not is_current_employer("Inc.", unnamed, date(2026, 12, 12))


def test_a_date_that_cant_be_read_only_hides_its_own_job(master: MasterResume) -> None:
    today = date(2026, 12, 12)
    held = _jobs_at(
        master,
        ("Riverbend Health", "Jan 2024", "Present"),
        ("Lakeshore Foods", "Summer 2019", "Ongoing"),
    )

    assert is_current_employer("Riverbend Health", held, today)
    assert not is_current_employer("Lakeshore Foods", held, today)
