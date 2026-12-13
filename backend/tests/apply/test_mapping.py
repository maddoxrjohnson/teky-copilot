import json
import time
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path
from typing import NamedTuple

import pytest

from teky.apply.adapters.choices import option_for
from teky.apply.answers import (
    DraftAnswer,
    DraftAnswers,
    bank_answer,
    deterministic_answer,
    map_answers,
    posted_pay_range,
    relocation_option_answer,
    source_answer,
)
from teky.apply.answers.agreements import (
    _ACK_OPTIONS,
    accuracy_warranty_answer,
    demographic_consent_answer,
    newsletter_answer,
    terms_box_answer,
    terms_read_ack_answer,
)
from teky.apply.answers.experience import experience_months, years_answer
from teky.apply.answers.llm import NEEDS_HUMAN
from teky.apply.answers.questionnaire import BY_ID
from teky.apply.answers.remember import remember
from teky.apply.answers.rules import (
    asks_county,
    based_in_job_location_answer,
    office_town,
    travel_answer,
)
from teky.apply.answers.source import asks_source, own_site_choice
from teky.apply.entries import major_aliases, major_names
from teky.apply.form import FieldKind, FormField, normalize_fields
from teky.apply.profile import EEO, BankAnswer, Clearance, Profile, SalaryRange, WorkPeriod
from teky.apply.sheet import (
    Answer,
    AnswerSheet,
    Documents,
    FileRef,
    JobContext,
    Source,
    Unanswered,
    pick_option,
)
from teky.ats.resolver import one_city, states_border
from teky.llm.fake import FakeLLM
from teky.resume.models import Experience, Fact, MasterResume

CAPTURES = Path(__file__).parents[1] / "fixtures" / "captures"
RESUME = Path("/tmp/resume.pdf")
YES_NO = ["Yes", "No"]


def field(label: str, kind: FieldKind = "text", options: list[str] | None = None) -> FormField:
    return FormField(key=f"#{label[:20]}", label=label, kind=kind, options=options or [])


def answer(
    f: FormField, profile: Profile, master: MasterResume, documents: Documents | None = None
) -> Answer:
    result = deterministic_answer(f, profile, master=master, documents=documents)
    assert isinstance(result, Answer), result
    return result


@pytest.mark.parametrize(
    "case",
    [
        ("First Name", "text", None, "Jordan"),
        ("Legal first name", "text", None, "Jordan"),
        ("Last Name", "text", None, "Rivera"),
        ("Surname", "text", None, "Rivera"),
        ("Preferred First Name", "text", None, "Jordy"),
        ("Middle name", "text", None, "Alexis"),
        ("Name", "text", None, "Jordan Rivera"),
        ("Full name", "text", None, "Jordan Rivera"),
        ("Email", "email", None, "jordan.rivera@example.com"),
        ("E-mail address", "text", None, "jordan.rivera@example.com"),
        ("Phone", "tel", None, "(555) 014-2290"),
        ("Mobile number", "text", None, "(555) 014-2290"),
        ("LinkedIn Profile", "url", None, "https://www.linkedin.com/in/jordan-rivera-example"),
        ("GitHub URL", "text", None, "https://github.com/jordan-rivera-example"),
        ("Website", "text", None, "https://jrivera.example.com"),
        ("Portfolio URL", "url", None, "https://jrivera.example.com"),
        ("Location (City)", "combobox", None, "Columbus, OH"),
        ("Current location", "text", None, "Columbus, OH"),
        ("City", "text", None, "Columbus"),
        ("State", "text", None, "OH"),
        ("Zip code", "text", None, "43210"),
        ("Address", "text", None, "1200 Example Ave, Apt 4"),
        ("Country", "combobox", ["Canada +1", "United States +1"], "United States +1"),
        ("Country", "select", ["Canada", "USA"], "USA"),
        (
            "Are you legally authorized to work in the United States?",
            "combobox",
            YES_NO,
            "Yes",
        ),
        ("Are you authorized to work lawfully in the US?", "radio", YES_NO, "Yes"),
        ("Will you now or in the future require visa sponsorship?", "radio", YES_NO, "No"),
        ("Do you require H-1B sponsorship?", "text", None, "No"),
        ("Are you willing to relocate?", "select", ["yes", "no"], "yes"),
        ("Earliest start date", "date", None, "2026-06-01"),
        ("When can you start?", "text", None, "June 1, 2026"),
        ("Desired salary", "text", None, "$120,000 - $125,000"),
        ("What is your expected graduation date?", "text", None, "May 2026"),
        ("Graduation year", "text", None, "2026"),
        ("Graduation date", "date", None, "2026-05-15"),
        ("GPA", "text", None, "3.78"),
        ("School", "text", None, "Northfield State University"),
        (
            "Degree",
            "select",
            ["Associate's", "B.S. in Computer Science"],
            "B.S. in Computer Science",
        ),
        ("Field of study", "text", None, "Computer Science"),
    ],
)
def test_profile_and_resume_facts(
    profile: Profile,
    master: MasterResume,
    case: tuple[str, FieldKind, list[str] | None, str],
) -> None:
    label, kind, options, expected = case
    result = answer(field(label, kind, options), profile, master)
    assert result.value == expected
    assert result.confidence >= 0.9


@pytest.mark.parametrize(
    "label",
    [
        "Preferred Location",
        "Excluded Location",
        "Preferred work location",
        "Desired location",
        "Location preferences",
        "Locations to exclude",
        "Which location are you applying to?",
        "Location(s) of interest",
        "Target location",
        "Ideal location",
        "Location you would like to work in",
        "Location to avoid",
        "Alternate location",
        "Second choice location",
        "What location do you prefer?",
        "Preferred City/Location",
        "Desired job location",
        "Location of preference",
    ],
)
def test_a_wanted_or_unwanted_location_is_not_his_home(
    profile: Profile, master: MasterResume, label: str
) -> None:
    assert not isinstance(deterministic_answer(field(label), profile, master=master), Answer)


@pytest.mark.parametrize("label", ["*Preferred location*", "Location *preferred office*"])
def test_an_emphasised_location_wish_is_not_his_home(
    profile: Profile, master: MasterResume, label: str
) -> None:
    (read,) = normalize_fields([{"key": "k", "label": label, "kind": "text"}])
    assert read.required is False
    assert not isinstance(deterministic_answer(read, profile, master=master), Answer)


@pytest.mark.parametrize(
    "label",
    [
        "Location",
        "Location (City, State preferred)",
        "Where are you located? (City and State preferred)",
        "City and state (preferred)",
        "Current location (if you prefer not to say, leave blank)",
        "Current location (please avoid abbreviations)",
    ],
)
def test_a_location_whose_format_is_preferred_is_still_his_home(
    profile: Profile, master: MasterResume, label: str
) -> None:
    assert answer(field(label), profile, master).value == "Columbus, OH"


@pytest.mark.parametrize(
    ("label", "expected"),
    [
        ("Current company", "Cobalt Labs"),
        ("Current title", "Software Engineering Intern, Platform"),
    ],
)
def test_the_current_job_is_the_one_still_going(
    profile: Profile, master: MasterResume, label: str, expected: str
) -> None:
    jobs = list(master.experience)
    jobs[0] = jobs[0].model_copy(update={"end": "Present"})
    working = master.model_copy(update={"experience": jobs})
    result = answer(field(label), profile, working)
    assert (result.value, result.source) == (expected, "resume")


@pytest.mark.parametrize(
    ("label", "expected"),
    [
        ("Current or Most Recent Employer", "Northfield State University, Systems Lab"),
        ("Most recent employer", "Northfield State University, Systems Lab"),
        ("Current or most recent job title", "Undergraduate Research Assistant"),
        ("Current Company (or most recent)", "Northfield State University, Systems Lab"),
        ("Name of most recent employer", "Northfield State University, Systems Lab"),
    ],
)
def test_most_recent_employer_falls_back_to_the_latest_job(
    profile: Profile, master: MasterResume, label: str, expected: str
) -> None:
    result = answer(field(label), profile, master)
    assert (result.value, result.source) == (expected, "resume")


@pytest.mark.parametrize(
    "label",
    [
        "Why are you leaving your most recent role?",
        "What did you accomplish at your most recent company?",
        "Reason for leaving most recent employer",
        "May we contact your most recent employer?",
    ],
)
def test_a_question_about_the_latest_job_is_not_answered_with_its_name(
    profile: Profile, master: MasterResume, label: str
) -> None:
    for kind in ("text", "textarea"):
        result = deterministic_answer(field(label, kind), profile, master=master)
        assert result is None or isinstance(result, Unanswered), result


@pytest.mark.parametrize(
    "label",
    [
        "Most recent employer phone number",
        "Most Recent Employer Phone",
        "Current employer phone",
        "Employer phone",
        "Company phone",
        "Supervisor phone number",
        "Reference phone number",
        "Emergency contact phone",
        "Most recent employer email",
        "Most recent employer website",
        "Most recent employer location",
        "Most recent employer zip code",
        "Most recent employer country",
        "Manager email",
        "Referee email",
        "Current employer address",
        "Most recent employer street address",
        "Employer mailing address",
        "Employer city",
        "Supervisor state",
        "Reference LinkedIn",
        "Manager GitHub",
        "Emergency phone number",
        "Parent/guardian phone number",
        "Spouse email",
        "Referring employee email",
        "Employee referral email",
        "Most recent employer start date",
        "Employer start date",
        "Supervisor start date",
        "Current employer start date",
        "Employer's start date",
        "Supervisor's start date",
        "Manager's start date",
        "Start date with employer",
        "Start date at employer",
        "Start Date (Employer)",
        "Start date - Employer",
        "Employer 1 Start Date",
        "Employer #2 Start Date",
        "Start Date at Employer #1",
        "Employer Name and Start Date",
        "Start date with supervisor",
        "Start date with this employer",
        "Current employer supervisor name",
        "Current employer contact person",
        "Current employer reference",
    ],
)
@pytest.mark.parametrize("kind", ["text", "tel"])
def test_another_partys_contact_details_are_never_his(
    profile: Profile, master: MasterResume, label: str, kind: FieldKind
) -> None:
    jobs = list(master.experience)
    jobs[0] = jobs[0].model_copy(update={"end": "Present"})
    working = master.model_copy(update={"experience": jobs})
    assert deterministic_answer(field(label, kind), profile, master=working) is None


@pytest.mark.parametrize(
    ("label", "expected"),
    [
        ("Most recent employer (optional)", "Northfield State University, Systems Lab"),
        (
            "Current or most recent employer (if applicable)",
            "Northfield State University, Systems Lab",
        ),
        ("Most recent employer name (required)", "Northfield State University, Systems Lab"),
        ("Most recent job title (optional)", "Undergraduate Research Assistant"),
        ("City (optional)", "Columbus"),
        ("Most recent employer *", "Northfield State University, Systems Lab"),
    ],
)
def test_most_recent_employer_ignores_a_trailing_qualifier(
    profile: Profile, master: MasterResume, label: str, expected: str
) -> None:
    assert answer(field(label), profile, master).value == expected


@pytest.mark.parametrize(
    ("label", "kind", "expected"),
    [
        ("Phone number", "tel", "(555) 014-2290"),
        ("Phone (required)", "tel", "(555) 014-2290"),
        ("Email", "email", "jordan.rivera@example.com"),
        ("Country", "text", "United States"),
        ("Current company", "text", "Cobalt Labs"),
        (
            "Which country do you live in? The company can only hire in these countries.",
            "text",
            "United States",
        ),
        ("Earliest start date", "text", "June 1, 2026"),
    ],
)
def test_his_own_details_are_still_answered(
    profile: Profile, master: MasterResume, label: str, kind: FieldKind, expected: str
) -> None:
    jobs = list(master.experience)
    jobs[0] = jobs[0].model_copy(update={"end": "Present"})
    working = master.model_copy(update={"experience": jobs})
    assert answer(field(label, kind), profile, working).value == expected


@pytest.mark.parametrize(
    ("label", "kind", "expected"),
    [
        ("Phone number where a recruiter can reach you", "tel", "(555) 014-2290"),
        ("Email a recruiter can contact you at", "email", "jordan.rivera@example.com"),
        ("Best phone number for the hiring manager to call you", "tel", "(555) 014-2290"),
        ("Phone number the employer can reach you on", "tel", "(555) 014-2290"),
    ],
)
def test_own_contact_is_answered_when_another_party_reaches_him(
    profile: Profile, master: MasterResume, label: str, kind: FieldKind, expected: str
) -> None:
    assert answer(field(label, kind), profile, master).value == expected


@pytest.mark.parametrize(
    "label",
    [
        "Emergency contact phone if we can't reach you",
        "Reference phone number to contact you",
        "Parent/guardian phone, in case we can't reach you",
        "Recruiter phone",
        "Recruiter email (if one will contact you)",
        "Agency recruiter email, so we can contact you",
        "Recruiter phone number that will call you",
        "Employer phone number where we can reach you",
        "Hiring manager phone if we can't reach you",
        "Manager phone if we can't reach you",
        "Employer email address to contact you",
        "Company LinkedIn that can reach you",
    ],
)
def test_a_third_partys_contact_stays_unanswered_even_when_it_mentions_you(
    profile: Profile, master: MasterResume, label: str
) -> None:
    assert deterministic_answer(field(label, "tel"), profile, master=master) is None


@pytest.mark.parametrize(
    "label",
    [
        "Earliest start date (hiring manager will confirm)",
        "What start date should we tell the hiring manager?",
        "When can you start with a new employer?",
    ],
)
def test_his_own_start_date_survives_a_passing_employer_mention(
    profile: Profile, master: MasterResume, label: str
) -> None:
    assert answer(field(label), profile, master).value == "June 1, 2026"


def test_a_run_of_stars_in_a_label_does_not_hang(profile: Profile, master: MasterResume) -> None:
    started = time.monotonic()
    deterministic_answer(field("*" * 40 + " x"), profile, master=master)
    deterministic_answer(field("Notes " + "*" * 40 + " Please describe"), profile, master=master)
    assert time.monotonic() - started < 1


def _with_jobs(master: MasterResume, *dates: tuple[str, str]) -> MasterResume:
    template = master.experience[0]
    jobs = [
        template.model_copy(update={"id": f"job{n}", "org": f"Org {n}", "start": s, "end": e})
        for n, (s, e) in enumerate(dates)
    ]
    return master.model_copy(update={"experience": jobs})


@pytest.mark.parametrize(
    ("dates", "expected"),
    [
        # An internship that hasn't started yet is not a job held.
        ((("May 2099", "Aug 2099"), ("May 2025", "Aug 2025")), "Org 1"),
        # An ongoing job further down beats one listed first that ended.
        ((("May 2025", "Aug 2025"), ("Jan 2024", "Current")), "Org 1"),
        ((("May 2025", "Aug 2025"), ("Jan 2024", "Present")), "Org 1"),
        ((("Jan 2023", "Jun 2023"), ("May 2025", "Aug 2025")), "Org 1"),
    ],
)
def test_most_recent_employer_reads_the_dates(
    profile: Profile, master: MasterResume, dates: tuple[tuple[str, str], ...], expected: str
) -> None:
    result = answer(field("Most recent employer"), profile, _with_jobs(master, *dates))
    assert (result.value, result.source) == (expected, "resume")


def test_most_recent_employer_refuses_a_date_it_cannot_read(
    profile: Profile, master: MasterResume
) -> None:
    working = _with_jobs(master, ("someday", "Aug 2025"))
    result = deterministic_answer(field("Most recent employer"), profile, master=working)
    assert isinstance(result, Unanswered), result


def test_most_recent_employer_reads_a_start_listing_two_terms(
    profile: Profile, master: MasterResume
) -> None:
    working = _with_jobs(master, ("Jun \u2013 Aug 2024, Jun", "Aug 2025"))
    result = answer(field("Current or Most Recent Employer"), profile, working)
    assert (result.value, result.source) == ("Org 0", "resume")
    strict = deterministic_answer(field("Current company"), profile, master=working)
    assert isinstance(strict, Unanswered), strict
    assert "no current job" in strict.reason


@pytest.mark.parametrize(
    "dates",
    [
        # A return internship with the second term still ahead: between terms he holds no job.
        ("Jun \u2013 Aug 2026, Jun", "Aug 2099"),
        # A start holding a whole closed range, with the end left at its default.
        ("Jan 2023 \u2013 May 2024", "Present"),
    ],
)
@pytest.mark.parametrize("label", ["Current company", "Current or Most Recent Employer"])
def test_a_span_start_that_has_not_ended_is_refused(
    profile: Profile, master: MasterResume, dates: tuple[str, str], label: str
) -> None:
    working = _with_jobs(master, dates, ("Sep 2025", "Dec 2025"))
    result = deterministic_answer(field(label), profile, master=working)
    assert isinstance(result, Unanswered), result


def test_an_ongoing_job_written_current_is_the_current_one(
    profile: Profile, master: MasterResume
) -> None:
    working = _with_jobs(master, ("May 2025", "Aug 2025"), ("Jan 2024", "Now"))
    result = answer(field("Current company"), profile, working)
    assert (result.value, result.source) == ("Org 1", "resume")


@pytest.mark.parametrize("label", ["Current company", "Current title"])
def test_a_past_job_is_never_given_as_the_current_one(
    profile: Profile, master: MasterResume, label: str
) -> None:
    result = deterministic_answer(field(label), profile, master=master)
    assert isinstance(result, Unanswered), result
    assert "no current job" in result.reason


def test_facts_from_the_resume_say_so(profile: Profile, master: MasterResume) -> None:
    no_education = profile.model_copy(update={"education": None})
    gpa = answer(field("GPA"), no_education, master)
    assert (gpa.value, gpa.source) == ("3.78/4.00", "resume")


@pytest.mark.parametrize(
    ("needs", "label", "expected"),
    [
        ((False, True), "Will you now or in the future require sponsorship?", "Yes"),
        ((False, True), "Do you currently require sponsorship?", "No"),
        ((False, True), "Will you in the future require sponsorship?", "Yes"),
        ((True, False), "Will you require visa sponsorship?", "Yes"),
    ],
)
def test_sponsorship_reads_the_tense_of_the_question(
    profile: Profile, master: MasterResume, needs: tuple[bool, bool], label: str, expected: str
) -> None:
    now, future = needs
    auth = profile.work_authorization.model_copy(
        update={"needs_sponsorship_now": now, "needs_sponsorship_future": future}
    )
    sponsored = profile.model_copy(update={"work_authorization": auth})
    assert answer(field(label, "radio", YES_NO), sponsored, master).value == expected


def with_auth(profile: Profile, **update: bool) -> Profile:
    auth = profile.work_authorization.model_copy(update=update)
    return profile.model_copy(update={"work_authorization": auth})


WITHOUT_SPONSORSHIP = [
    "Are you legally authorized to work in the United States without requiring visa "
    "sponsorship now or in the future?",
    "Are you currently authorized to work in the United States without the need for "
    "sponsorship now or in the future?",
    "Are you authorized to work lawfully in the United States for Blend without company "
    "sponsorship?",
    "Are you legally authorized to work in United States without sponsorship?",
    "Are you eligible to work in the US for any employer without restriction or sponsorship?",
    "Can you work in the US without visa sponsorship?",
    "Do you have US work authorization without the need for sponsorship?",
    "Are you able to work in the US without sponsorship now or at any time in the future?",
    "Are you legally allowed to work in the United States without sponsorship?",
    "Are you eligible to work in the US and will not require sponsorship?",
]


@pytest.mark.parametrize("label", WITHOUT_SPONSORSHIP)
@pytest.mark.parametrize(
    ("update", "expected"),
    [
        ({"authorized_us": True, "needs_sponsorship_now": False}, "Yes"),
        ({"authorized_us": True, "needs_sponsorship_now": True}, "No"),
        ({"authorized_us": True, "needs_sponsorship_future": True}, "No"),
        ({"authorized_us": False}, "No"),
    ],
)
def test_authorized_without_sponsorship_asks_whether_he_needs_none(
    profile: Profile, master: MasterResume, label: str, update: dict[str, bool], expected: str
) -> None:
    result = answer(field(label, "radio", YES_NO), with_auth(profile, **update), master)
    assert (result.value, result.source) == (expected, "profile")


@pytest.mark.parametrize(
    ("label", "expected"),
    [
        ("Are you authorized to work in the US without sponsorship now?", "Yes"),
        ("Are you authorized to work in the US without sponsorship in the future?", "No"),
    ],
)
def test_authorized_without_sponsorship_reads_the_tense_of_the_question(
    profile: Profile, master: MasterResume, label: str, expected: str
) -> None:
    later = with_auth(profile, needs_sponsorship_now=False, needs_sponsorship_future=True)
    assert answer(field(label, "radio", YES_NO), later, master).value == expected


@pytest.mark.parametrize(
    "label",
    [
        "Are you authorized to work in the US without sponsorship, and will you continue to be?",
        "Will you remain authorized to work in the US without sponsorship?",
    ],
)
def test_authorized_without_sponsorship_is_no_while_he_needs_it_today(
    profile: Profile, master: MasterResume, label: str
) -> None:
    today = with_auth(profile, needs_sponsorship_now=True, needs_sponsorship_future=False)
    assert answer(field(label, "radio", YES_NO), today, master).value == "No"


@pytest.mark.parametrize(
    ("label", "expected"),
    [
        ("Are you authorized to work in the US, or will you require sponsorship?", "Yes"),
        ("If authorized to work, will you require sponsorship in the future?", "Yes"),
        ("Will you now or in the future require sponsorship?", "Yes"),
        ("Are you able to work in the US, or do you need sponsorship?", "Yes"),
        ("Do you need sponsorship for work authorization?", "Yes"),
        ("Will you require sponsorship to obtain work authorization?", "Yes"),
        (
            "Will you require sponsorship to maintain your work authorization without "
            "interruption?",
            "Yes",
        ),
    ],
)
def test_asking_whether_he_requires_sponsorship_is_not_inverted(
    profile: Profile, master: MasterResume, label: str, expected: str
) -> None:
    later = with_auth(profile, needs_sponsorship_now=False, needs_sponsorship_future=True)
    assert answer(field(label, "radio", YES_NO), later, master).value == expected


@pytest.mark.parametrize(
    "label",
    [
        "Are you authorized to work in the US without sponsorship, or will you require it?",
        "Are you authorized to work in the US without Blend sponsorship?",
        "Is there anything that would prevent you from being authorized to work in the United "
        "States without sponsorship?",
        "Is there anything preventing you from being eligible to work in the US without "
        "sponsorship?",
        "Are you subject to any agreement that restricts your right to work for Acme without "
        "sponsorship?",
        "Are you eligible to work in Canada without sponsorship?",
        "Are you legally authorized to work in the US without restriction, or require sponsorship?",
        "Are you legally authorized to work in the US without restrictions or need sponsorship?",
        "Do you have any limitations on being authorized to work in the US without sponsorship?",
        "Are you authorized to work in the US without sponsorship, or are you limited to one "
        "employer?",
        "Can you work without restrictions, or will you require sponsorship?",
        "Will you be able to work without sponsorship, or need it later?",
        "Is there any reason you wouldn't be able to work in the US without sponsorship?",
        "Is there any reason you wouldn't be allowed to work in the US without sponsorship?",
        "Is there any reason you wouldn't be authorized to work in the US without sponsorship?",
        "Do you foresee a time when you won't be able to work in the US without sponsorship?",
        "Will you never be able to work in the US without sponsorship?",
        "Are you authorized to work in the US and do not require sponsorship at this time, but "
        "will later?",
        "Are you authorized to work in the US and do not need sponsorship now, but will in the "
        "future?",
        "If you are legally authorized to work in the US and do not require sponsorship, select "
        "No.",
        "If you are legally authorized to work in the US without sponsorship, select No.",
        "Are you authorized to work in the US and will not now or in the future require "
        "sponsorship?",
        "Are you authorized to work in the US and will not require H-1B sponsorship?",
        "Are you authorized to work in the US without any form of sponsorship?",
        "Are you authorized to work in the US and will you not need sponsorship?",
    ],
)
def test_an_unclear_without_sponsorship_question_waits_for_him(
    profile: Profile, master: MasterResume, label: str
) -> None:
    result = deterministic_answer(field(label, "radio", YES_NO), profile, master=master)
    assert isinstance(result, Unanswered), result


@pytest.mark.parametrize(
    "label",
    [
        "Are you eligible to work full-time in Hungary without a work permit?",
        "Are you legally authorized to work in Germany?",
        "Do you have the right to work in the UK?",
        "Are you authorized to work in Canada?",
        "Are you legally eligible to work in the European Union?",
        "Are you authorized to work in the US or Canada?",
        "Will you now or in the future require visa sponsorship to work in Germany?",
        "Do you currently have Canadian work authorization?",
        "Are you eligible to work in the European Economic Area?",
        "Do you have the right to work in Britain?",
        "Are you authorized to work in Malta?",
        "Are you authorized to work in Cyprus?",
        "Are you authorized to work in Russia?",
        "Are you authorized to work in Peru?",
        "Are you authorized to work in Holland?",
        "Are you authorized to work in Ghana?",
        "Are you authorized to work in the Dominican Republic?",
        "Are you authorized to work in any EMEA country?",
        "Are you authorized to work in LATAM?",
        "Are you authorized to work in Asia?",
        "Are you authorized to work in Latin America?",
        "Are you authorized to work in the Nordics?",
        "Do you hold the right to work in a European country?",
        "Will you require a German work visa sponsorship?",
        "Do you require Canadian visa sponsorship?",
    ],
)
def test_work_authorization_for_another_country_waits_for_him(
    profile: Profile, master: MasterResume, label: str
) -> None:
    result = deterministic_answer(field(label, "radio", YES_NO), profile, master=master)
    assert isinstance(result, Unanswered), result


def test_work_authorization_select_for_another_country_waits_for_him(
    profile: Profile, master: MasterResume
) -> None:
    options = [
        "Yes, I'm a Hungarian citizen",
        "Yes, I'm an EU citizen",
        "Yes, I have a Residence Card for Third-country National Family Member of EEA National "
        "or a Permanent Resident Card that allows me to work full-time",
        "I have a Residence Permit with remark: Tanulmányi",
        "None of the above; other",
    ]
    label = "Are you eligible to work full-time in Hungary without a work permit?"
    result = deterministic_answer(field(label, "select", options), profile, master=master)
    assert isinstance(result, Unanswered), result
    assert "US work authorization only" in result.reason


@pytest.mark.parametrize(
    "label",
    [
        "Are you currently authorized to work in the US without sponsorship? Candidates on OPT "
        "should answer No.",
        "Are you able to continue working without sponsorship after your OPT ends?",
        "Are you able to continue working without sponsorship after OPT ends?",
    ],
)
@pytest.mark.parametrize(
    "update", [{}, {"needs_sponsorship_now": True}, {"needs_sponsorship_future": True}]
)
def test_a_without_sponsorship_question_naming_a_status_waits_for_him(
    profile: Profile, master: MasterResume, label: str, update: dict[str, bool]
) -> None:
    result = deterministic_answer(
        field(label, "radio", YES_NO), with_auth(profile, **update), master=master
    )
    assert isinstance(result, Unanswered), result


@pytest.mark.parametrize(
    ("label", "expected"),
    [
        ("Are you authorized to work in the US without sponsorship now or at any time?", "No"),
        ("Are you authorized to work in the US without sponsorship now or ever?", "No"),
        (
            "Are you currently authorized to work in the US without sponsorship, and will you "
            "continue to be?",
            "No",
        ),
        ("Do you require sponsorship now or at any time?", "Yes"),
    ],
)
def test_sponsorship_at_any_time_counts_the_future(
    profile: Profile, master: MasterResume, label: str, expected: str
) -> None:
    later = with_auth(profile, needs_sponsorship_now=False, needs_sponsorship_future=True)
    assert answer(field(label, "radio", YES_NO), later, master).value == expected


SPONSORSHIP_QUESTION = "Will you now or will you in the future require employment visa sponsorship?"
SPONSORSHIP_PAIRS = [
    [
        "Yes, I will require Example Legal to sponsor my employment",
        "No, I do not require sponsorship to work in the country where this role is located",
    ],
    ["Yes, I will require sponsorship", "No, I will not require sponsorship now or in the future"],
]


@pytest.mark.parametrize("options", SPONSORSHIP_PAIRS)
def test_a_sponsorship_statement_is_picked_from_the_profile(
    profile: Profile, master: MasterResume, options: list[str]
) -> None:
    _, no = options
    result = answer(field(SPONSORSHIP_QUESTION, "radio", options), profile, master)
    assert (result.value, result.source) == (no, "profile")


@pytest.mark.parametrize("options", SPONSORSHIP_PAIRS)
@pytest.mark.parametrize(
    "update",
    [
        {"needs_sponsorship_now": True, "needs_sponsorship_future": False},
        {"needs_sponsorship_now": False, "needs_sponsorship_future": True},
        {"needs_sponsorship_now": True, "needs_sponsorship_future": True},
        {
            "authorized_us": False,
            "needs_sponsorship_now": False,
            "needs_sponsorship_future": False,
        },
    ],
    ids=["now only", "future only", "both", "not authorized"],
)
def test_a_sponsorship_statement_waits_for_a_profile_that_does_not_match(
    profile: Profile, master: MasterResume, options: list[str], update: dict[str, bool]
) -> None:
    auth = profile.work_authorization.model_copy(update=update)
    other = profile.model_copy(update={"work_authorization": auth})
    result = deterministic_answer(
        field(SPONSORSHIP_QUESTION, "radio", options), other, master=master
    )
    assert isinstance(result, Unanswered), result


@pytest.mark.parametrize(
    "options",
    [
        ["Yes, I will require sponsorship", "No, but I will require sponsorship in the future"],
        ["Yes, I will require sponsorship", "No, I am a U.S. citizen"],
        ["Other", "No, I do not require sponsorship at this time"],
        ["Yes, I will require sponsorship", "No, I do not require sponsorship at this time"],
        [
            "No, I do not require sponsorship",
            "No, I will not require sponsorship now or in the future",
        ],
        ["Yes, I will require sponsorship", "Yes, I will require sponsorship for an H-1B"],
        [
            "Yes, I will require sponsorship",
            "No, I do not require sponsorship to work in any country",
        ],
        ["Yes, I will require sponsorship", "No, I currently do not require sponsorship"],
    ],
)
def test_a_sponsorship_statement_waits_for_him(
    profile: Profile, master: MasterResume, options: list[str]
) -> None:
    result = deterministic_answer(
        field(SPONSORSHIP_QUESTION, "radio", options), profile, master=master
    )
    assert isinstance(result, Unanswered), result


AUTH_STATEMENTS = [
    "I am authorized to work in this country for any employer",
    "I am authorized to work in this country for my present employer only",
    "I require sponsorship to work in this country",
]


@pytest.mark.parametrize(
    "options",
    [
        AUTH_STATEMENTS,
        [
            "I am legally authorized to work in the U.S. and will not require sponsorship",
            "I will require sponsorship now or in the future",
        ],
        [
            "Yes, I am authorized to work in the US and do not require visa sponsorship",
            "I will require sponsorship",
        ],
        [
            "I am eligible to work for any employer and will never require sponsorship",
            "I will require sponsorship",
        ],
        [
            "I am authorized to work in the United States for any employer",
            "I will require visa sponsorship",
            "I need an I-9 form explained",
        ],
    ],
)
def test_a_work_authorization_statement_is_picked_when_no_sponsorship_is_ever_needed(
    profile: Profile, master: MasterResume, options: list[str]
) -> None:
    result = answer(field("Work Authorization:", "select", options), profile, master)
    assert (result.value, result.source) == (options[0], "profile")


@pytest.mark.parametrize(
    "update",
    [
        {"needs_sponsorship_future": True},
        {"needs_sponsorship_now": True},
        {"authorized_us": False},
    ],
)
def test_a_work_authorization_statement_waits_for_him_when_sponsorship_comes_in(
    profile: Profile, master: MasterResume, update: dict[str, bool]
) -> None:
    auth = profile.work_authorization.model_copy(update=update)
    other = profile.model_copy(update={"work_authorization": auth})
    f = field("Work Authorization:", "select", AUTH_STATEMENTS)
    assert isinstance(deterministic_answer(f, other, master=master), Unanswered)


@pytest.mark.parametrize(
    "options",
    [
        [
            "I am authorized to work for any employer",
            "I am a U.S. citizen authorized to work for any employer",
        ],
        ["I am not authorized to work for any employer", "Other"],
        ["I am temporarily authorized to work for any employer", "Other"],
        ["U.S. Citizen", "Permanent Resident", "Visa holder"],
        # Picking the one "any employer" line would claim the status it names, or the
        # citizenship the other lines offer.
        [
            "U.S. Citizen",
            "Green Card Holder",
            "Authorized to work for any employer (EAD/OPT)",
            "Require sponsorship",
        ],
        [
            "I am a U.S. citizen or permanent resident authorized to work for any employer",
            "I will require sponsorship",
            "Other",
        ],
        ["I am authorized to work for any employer on an F-1 OPT visa", "Other"],
        ["I am authorized to work without restriction and require sponsorship", "Other"],
        [
            "I am authorized to work and do not need sponsorship at this time, "
            "though I will in the future",
            "Other",
        ],
        ["I am authorized to work for any employer until my EAD expires", "Other"],
        ["I am authorized to work and do not need sponsorship now, I will later", "Other"],
        ["I have the right to work in the UK for any employer", "Other"],
        ["Authorized to work for any employer (L-2 / H-4)", "Other"],
        ["F1 student, authorized for any employer", "Other"],
        ["Authorized for any employer (H1-B transfer)", "Other"],
        ["Authorized to work for any employer as a naturalized national", "Other"],
        ["Authorized for any employer for the next 12 months", "Other"],
        ["Authorized to work without sponsorship for 3 years", "Other"],
        ["Authorized to work for any employer for now", "Other"],
        ["Authorized to work for any employer, pending renewal", "Other"],
        ["I do not need sponsorship at this time and am authorized to work", "Other"],
        ["I am authorized to work in any country for any employer", "Other"],
        ["I am authorized to work in my country for any employer", "Other"],
        ["I am authorized to work for my employer and do not need sponsorship", "Other"],
        ["I am authorized to work for this employer without sponsorship", "Other"],
        ["I am authorized to work for any employer", "I hold a valid work visa"],
    ],
)
def test_a_work_authorization_statement_that_isnt_one_clear_fit_is_left(
    profile: Profile, master: MasterResume, options: list[str]
) -> None:
    f = field("Work Authorization:", "select", options)
    assert isinstance(deterministic_answer(f, profile, master=master), Unanswered)


@pytest.mark.parametrize(
    "options", [["Yes", "No", "Yes, but I will require sponsorship"], ["Yes", "No, I will need it"]]
)
def test_a_plain_yes_still_answers_authorization_beside_sponsorship_options(
    profile: Profile, master: MasterResume, options: list[str]
) -> None:
    f = field("Are you legally authorized to work in the US?", "select", options)
    assert answer(f, profile, master).value == "Yes"


WD_AGREEMENT = (
    "Are you currently party to any employment, consulting or personal services agreement that "
    "(i) restricts your right to terminate such agreements or (ii) restricts your right to work "
    "for WD immediately upon hire?"
)


@pytest.mark.parametrize(
    "label",
    [
        WD_AGREEMENT,
        "Are you subject to any obligation that would restrict your right to work for this "
        "company?",
        "Are you restricted in your right to work for Acme immediately upon hire?",
        "Do you have any obligations to a current or former employer that would limit your right "
        "to work here?",
        "Is there anything that would prevent you from being eligible to work for Acme "
        "immediately?",
        "Do you have any restrictions on your right to work in the US?",
        "Is your right to work in the US restricted in any way?",
    ],
)
def test_an_agreement_restricting_the_right_to_work_is_not_work_authorization(
    profile: Profile, master: MasterResume, label: str
) -> None:
    f = field(label, "radio", ["Yes", "No"])
    assert not isinstance(deterministic_answer(f, profile, master=master), Answer)


@pytest.mark.parametrize(
    "label",
    [
        "Are you legally authorized or have the legal right to work in the country you have "
        "selected?",
        "Are you legally authorized to work in the United States without restriction?",
        "Are you authorized to work in the US without any restrictions?",
        "Are you authorized to work in New Mexico?",
    ],
)
def test_right_to_work_questions_still_answer_from_work_authorization(
    profile: Profile, master: MasterResume, label: str
) -> None:
    result = answer(field(label, "radio", ["Yes", "No"]), profile, master)
    assert result.value == ("Yes" if profile.work_authorization.authorized_us else "No")
    assert result.source == "profile"


@pytest.mark.parametrize(
    ("label", "options"),
    [
        (
            "Will you require visa sponsorship?",
            [
                "No, but I will require sponsorship in the future",
                "No, I will not require sponsorship",
                "Yes",
            ],
        ),
        ("Will you require visa sponsorship?", ["Yes", "No, but I will in the future"]),
        ("Are you willing to relocate?", ["Yes, I am", "No"]),
    ],
)
def test_a_yes_or_no_fact_never_picks_a_qualified_option(
    profile: Profile, master: MasterResume, label: str, options: list[str]
) -> None:
    result = deterministic_answer(field(label, "radio", options), profile, master=master)
    assert isinstance(result, Unanswered), result


def with_clearance(profile: Profile, clearance: Clearance | None) -> Profile:
    auth = profile.work_authorization.model_copy(update={"clearance": clearance})
    return profile.model_copy(update={"work_authorization": auth})


@pytest.mark.parametrize("clearance", ["none", "willing"])
@pytest.mark.parametrize(
    "label",
    [
        "Do you have a TS SCI w/ Poly Clearance?",
        "Do you hold a US Security Clearance?",
        "Do you currently hold an active Secret clearance?",
        "Do you possess any type of Government Clearance?",
        "Do you hold a current, active DoD or IC security clearance?",
        "Do you hold a current, active DoD or IC security clearance? \n\nNote: Misrepresentation "
        "of security clearance status is fraud. False statements made in connection with a "
        "federal security clearance investigation are a violation of 18 U.S.C. § 1001 and may "
        "result in criminal penalties, in addition to immediate disqualification from "
        "consideration for this position.",
    ],
)
def test_holding_a_clearance_is_no_when_the_profile_has_none(
    profile: Profile, master: MasterResume, clearance: Clearance, label: str
) -> None:
    held = with_clearance(profile, clearance)
    result = answer(field(label, "radio", YES_NO), held, master)
    assert (result.value, result.source) == ("No", "profile")


@pytest.mark.parametrize("clearance", ["none", "willing"])
def test_clearance_held_on_an_unread_combobox_is_no_among_yes_and_no(
    profile: Profile, master: MasterResume, clearance: Clearance
) -> None:
    label = (
        "Do you hold a current, active DoD or IC security clearance? \n\nNote: Misrepresentation "
        "of security clearance status is fraud."
    )
    result = answer(field(label, "combobox", []), with_clearance(profile, clearance), master)
    assert (result.value, result.source) == ("No", "profile")
    assert result.only_among == ["Yes", "No"]
    assert result.exact_name


LEVEL_QUESTION = "If you hold an active DOD or IC security clearance, what level?"
LEVELS = ["Secret", "Top Secret", "Top Secret/SCI", "TS/SCI Poly", "None"]
STATUSES = ["None", "Confidential", "Secret", "Top Secret", "Top Secret/SCI"]


@pytest.mark.parametrize("clearance", ["none", "willing"])
@pytest.mark.parametrize(
    ("label", "kind", "options", "expected"),
    [
        (
            "If you hold an active DOD or IC security clearance, what level?",
            "checkbox",
            LEVELS,
            ["None"],
        ),
        (
            "What is your current U.S. security clearance status?",
            "checkbox",
            STATUSES,
            ["None"],
        ),
        ("What is your current U.S. security clearance status?", "select", STATUSES, "None"),
        ("What is your current U.S. security clearance status?", "radio", STATUSES, "None"),
        ("Security clearance level", "select", STATUSES, "None"),
    ],
)
def test_clearance_level_question_is_none_when_the_profile_has_none(
    profile: Profile,
    master: MasterResume,
    *,
    clearance: Clearance,
    label: str,
    kind: FieldKind,
    options: list[str],
    expected: str | list[str],
) -> None:
    result = answer(field(label, kind, options), with_clearance(profile, clearance), master)
    assert (result.value, result.source) == (expected, "profile")


# Clearance questions that aren't "do you hold one now", which "none" doesn't answer.
NOT_HELD_NOW = [
    "Are you currently a U.S. citizen, as required for clearance?",
    "Do you have U.S. citizenship (required for security clearance)?",
    "Do you understand that this position requires an active security clearance?",
    "This position requires an active Secret clearance. Do you acknowledge this requirement?",
    "Do you have anything in your background that would prevent you from receiving a "
    "security clearance?",
    "Do you have any reason you could not be granted a security clearance?",
    "Would you have any issue getting a security clearance?",
    "Have you ever held a security clearance?",
    "Have you previously held a security clearance?",
    "Do you have experience working on programs that require a security clearance?",
    "Do you have any dual citizenship or foreign contacts that could affect a clearance?",
    "Do you hold an active clearance? Note: this position requires one.",
    "Do you hold an active clearance? Would you be willing to obtain one?",
    "Do you hold an active security clearance? Clearances inactive for less than 24 months count.",
    "Do you have an active or current clearance? (Current means inactive for less than 24 months.)",
    "Do you hold an active clearance? Answer Yes if yours lapsed within the last two years.",
]


@pytest.mark.parametrize(
    ("label", "kind", "clearance"),
    [
        ("Are you willing to obtain a security clearance?", "radio", "willing"),
        ("Are you able to obtain a TS/SCI clearance?", "radio", "none"),
        ("Are you eligible for a security clearance?", "radio", "willing"),
        ("Do you have a TS SCI w/ Poly Clearance?", "radio", None),
        ("Do you have a TS SCI w/ Poly Clearance?", "radio", "secret"),
        ("Do you have a TS SCI w/ Poly Clearance?", "radio", "top_secret"),
        ("Describe your security clearance", "textarea", "willing"),
        *[
            (label, kind, c)
            for label in NOT_HELD_NOW
            for kind in ("radio", "combobox")
            for c in ("none", "willing")
        ],
    ],
)
def test_a_clearance_question_the_profile_cant_answer_is_left_alone(
    profile: Profile,
    master: MasterResume,
    label: str,
    kind: FieldKind,
    clearance: Clearance | None,
) -> None:
    f = field(label, kind, YES_NO if kind == "radio" else None)
    assert deterministic_answer(f, with_clearance(profile, clearance), master=master) is None


@pytest.mark.parametrize(
    ("label", "expected"),
    [
        ("Are you legally authorized to work in the United States?", "Yes"),
        ("Will you now or in the future require visa sponsorship?", "No"),
        ("Are you willing to relocate?", "Yes"),
    ],
)
def test_other_yes_no_facts_on_an_unread_combobox_are_typed_without_a_menu_check(
    profile: Profile, master: MasterResume, label: str, expected: str
) -> None:
    result = answer(field(label, "combobox", []), profile, master)
    assert (result.value, result.only_among) == (expected, [])


@pytest.mark.parametrize(
    ("label", "kind", "clearance", "options"),
    [
        *[(LEVEL_QUESTION, "checkbox", c, LEVELS) for c in ("secret", "top_secret", None)],
        (LEVEL_QUESTION, "checkbox", "willing", LEVELS[:-1]),
        (LEVEL_QUESTION, "checkbox", "none", [*LEVELS[:-1], "None, but willing to obtain"]),
        (LEVEL_QUESTION, "checkbox", "none", [*LEVELS, "No clearance"]),
        ("What is the highest level of clearance you have held?", "select", "none", LEVELS),
        ("What level of clearance are you willing to obtain?", "select", "willing", LEVELS),
        *[
            (label, "select", "willing", STATUSES)
            for label in (
                "Which clearance level would you be able to attain?",
                "What level of clearance could you get?",
                "If selected, which clearance level would you need sponsored?",
                "What clearance level does this role need?",
                "What level of clearance did you have at your last job?",
            )
        ],
        ("Which clearance levels are you interested in?", "checkbox", "willing", STATUSES),
        (
            "What is your visa status? A security clearance may be needed.",
            "select",
            "willing",
            ["None", "H-1B", "F-1"],
        ),
        *[
            ("What is your clearance status?", "radio", "willing", options)
            for options in (
                ["None", "None, but willing to obtain", "Active Secret"],
                ["None", "Willing to obtain", "Active Secret"],
            )
        ],
        (LEVEL_QUESTION, "checkbox", "willing", [*LEVELS, "None, but willing to obtain"]),
    ],
)
def test_a_clearance_level_question_the_profile_cant_answer_is_left_alone(
    profile: Profile,
    master: MasterResume,
    *,
    label: str,
    kind: FieldKind,
    clearance: Clearance | None,
    options: list[str],
) -> None:
    f = field(label, kind, options)
    assert deterministic_answer(f, with_clearance(profile, clearance), master=master) is None


@pytest.mark.parametrize(
    ("label", "expected"),
    [
        (
            "Are you legally authorized to work in the United States? "
            "This role requires a security clearance.",
            "Yes",
        ),
        ("Are you willing to relocate? This role requires an active clearance.", "Yes"),
    ],
)
def test_a_clearance_mention_doesnt_hide_the_rule_that_answers(
    profile: Profile, master: MasterResume, label: str, expected: str
) -> None:
    none = with_clearance(profile, "none")
    result = answer(field(label, "radio", YES_NO), none, master)
    assert (result.value, result.source) == (expected, "profile")


async def test_a_willingness_to_obtain_question_goes_to_the_saved_answers(
    profile: Profile, master: MasterResume
) -> None:
    f = field("Are you willing to obtain a security clearance?", "radio", YES_NO)
    willing = with_clearance(profile, "willing")
    sheet = await map_answers([f], willing, master=master)
    assert [u.field_key for u in sheet.unanswered] == [f.key]

    saved = BankAnswer(patterns=[f.label], answer="Yes", kind="yes_no")
    banked = willing.model_copy(update={"answer_bank": [*willing.answer_bank, saved]})
    sheet = await map_answers([f], banked, master=master)
    assert [(a.value, a.source) for a in sheet.answers] == [("Yes", "answer_bank")]


async def test_recording_consent_stops_until_he_has_answered_once(
    profile: Profile, master: MasterResume
) -> None:
    f = FormField(
        key='input[type=radio][name$="__systemfield_recording_consent"]',
        label="Interview Recording Consent",
        kind="radio",
        required=True,
        options=["Yes, I consent to be recorded", "Opt out of recording"],
    )
    reply = DraftAnswer(
        field_key=f.key, value="Yes, I consent to be recorded", confidence=0.9, rationale=""
    )
    llm = FakeLLM({"DraftAnswers": [DraftAnswers(answers=[reply])]})

    sheet = await map_answers([f], profile, master=master, llm=llm)

    assert llm.calls == []
    assert sheet.answers == []
    [missing] = sheet.unanswered
    assert missing.field_key == f.key

    saved = BankAnswer(
        patterns=["interview recording consent"],
        answer="Opt out of recording",
        kind="choice",
        strict=True,
        field="_systemfield_recording_consent",
    )
    sheet = await map_answers([f], with_bank(profile, saved), master=master, llm=llm)
    assert [(a.value, a.source) for a in sheet.answers] == [("Opt out of recording", "answer_bank")]
    assert llm.calls == []


async def test_recording_consent_stop_says_a_stale_saved_answer_is_replaced(
    profile: Profile, master: MasterResume
) -> None:
    f = FormField(
        key='input[type=radio][name$="__systemfield_recording_consent"]',
        label="Interview Recording Consent",
        kind="radio",
        required=True,
        options=["Yes, I consent to be recorded", "Opt out of recording"],
    )
    saved = BankAnswer(
        patterns=["interview recording consent"],
        answer="Decline to be recorded",
        kind="choice",
        strict=True,
        field="_systemfield_recording_consent",
    )
    llm = FakeLLM({})

    sheet = await map_answers([f], with_bank(profile, saved), master=master, llm=llm)

    assert llm.calls == []
    assert sheet.answers == []
    [missing] = sheet.unanswered
    assert "Decline to be recorded" in missing.reason
    assert "replaces" in missing.reason


GREENHOUSE_EEO = {
    "Gender": ["Male", "Female", "Decline To Self Identify"],
    "Are you Hispanic/Latino?": ["Yes", "No", "Decline To Self Identify"],
    "Veteran Status": [
        "I am not a protected veteran",
        "I identify as one or more of the classifications of protected veteran",
        "I don't wish to answer",
    ],
    "Disability Status": [
        "Yes, I have a disability, or have had one in the past",
        "No, I do not have a disability and have not had one in the past",
        "I do not want to answer",
    ],
    "Race": [
        "American Indian or Alaskan Native",
        "Asian",
        "Black or African American",
        "White",
        "Two or More Races",
        "Decline to self-identify",
    ],
}


def test_eeo_questions_decline_by_default(profile: Profile, master: MasterResume) -> None:
    declining = profile.model_copy(update={"eeo": EEO()})
    for label, options in GREENHOUSE_EEO.items():
        result = answer(field(label, "combobox", options), declining, master)
        assert result.value == options[-1], label
        assert result.source == "default"


@pytest.mark.parametrize(
    ("eeo", "label", "expected"),
    [
        (EEO(gender="female"), "Gender", "Female"),
        (EEO(gender="male"), "Gender", "Male"),
        (EEO(hispanic_latino="no"), "Are you Hispanic/Latino?", "No"),
        (EEO(veteran="not_veteran"), "Veteran Status", "I am not a protected veteran"),
        (
            EEO(veteran="protected_veteran"),
            "Veteran Status",
            "I identify as one or more of the classifications of protected veteran",
        ),
        (
            EEO(disability="no"),
            "Disability Status",
            "No, I do not have a disability and have not had one in the past",
        ),
        (EEO(race="black"), "Race", "Black or African American"),
        (EEO(race="two_or_more"), "Race", "Two or More Races"),
    ],
)
def test_eeo_answers_given_in_the_profile(
    profile: Profile, master: MasterResume, eeo: EEO, label: str, expected: str
) -> None:
    sharing = profile.model_copy(update={"eeo": eeo})
    result = answer(field(label, "select", GREENHOUSE_EEO[label]), sharing, master)
    assert (result.value, result.source) == (expected, "profile")


def test_a_disability_group_under_a_plain_legend_is_still_the_disability_question(
    profile: Profile, master: MasterResume
) -> None:
    # Form CC-305 as a checkbox group: the legend only says to tick one box.
    options = GREENHOUSE_EEO["Disability Status"]
    group = field("Please check one of the boxes below:", "checkbox", options)
    sharing = profile.model_copy(update={"eeo": EEO(disability="no")})
    result = answer(group, sharing, master)
    assert (result.value, result.source) == ([options[1]], "profile")


def test_an_option_naming_a_disability_doesnt_make_any_question_the_disability_one(
    profile: Profile, master: MasterResume
) -> None:
    asks = field(
        "Will you need an accommodation to interview?",
        "radio",
        ["Yes, due to a disability", "Yes, for another reason", "No"],
    )
    sharing = profile.model_copy(update={"eeo": EEO(disability="no")})
    assert deterministic_answer(asks, sharing, master=master) is None


OFCCP_RACE = [
    "American Indian or Alaska Native (Not Hispanic or Latino)",
    "Asian (Not Hispanic or Latino)",
    "Black or African American (Not Hispanic or Latino)",
    "Hispanic or Latino",
    "Native Hawaiian or Other Pacific Islander (Not Hispanic or Latino)",
    "Two or More Races (Not Hispanic or Latino)",
    "White (Not Hispanic or Latino)",
    "Decline to self-identify",
]


@pytest.mark.parametrize(
    ("race", "expected"),
    [
        ("hispanic", "Hispanic or Latino"),
        ("asian", "Asian (Not Hispanic or Latino)"),
        ("american_indian", "American Indian or Alaska Native (Not Hispanic or Latino)"),
    ],
)
def test_race_on_an_ofccp_list(
    profile: Profile, master: MasterResume, race: str, expected: str
) -> None:
    sharing = profile.model_copy(update={"eeo": EEO(race=race)})  # type: ignore[arg-type]
    result = answer(field("Race", "select", OFCCP_RACE), sharing, master)
    assert result.value == expected


def test_files_come_from_the_applications_documents(profile: Profile, master: MasterResume) -> None:
    documents = Documents(resume=RESUME)
    result = answer(field("Resume/CV", "file"), profile, master, documents)
    assert result.value == FileRef(kind="resume", path=RESUME)
    assert result.confidence == 1.0
    cover = deterministic_answer(
        field("Cover Letter", "file"), profile, master=master, documents=documents
    )
    assert isinstance(cover, Unanswered)
    assert "cover letter" in cover.reason


@pytest.mark.parametrize(
    "f",
    [
        field("Email me about future openings", "checkbox", ["Email me about future openings"]),
        field("Please state why you are interested in this role", "textarea"),
        field("How many years of Kubernetes experience do you have?"),
        field("Transcript", "file"),
        field(
            'If you answered "Yes" and are a former LM employee: Enter the LM Person/Employee ID '
            'you received while working with us. If you answered "Yes" and were a contractor or '
            "vendor: Enter the name of the company that paid you when you provided services to "
            "Lockheed Martin (you must have had an LM email address or badge). If you answered "
            '"No", enter N/A.'
        ),
        field("Do you have a relative who works here? Give their name and phone number."),
    ],
)
def test_unrelated_questions_are_left_alone(
    profile: Profile, master: MasterResume, f: FormField
) -> None:
    assert deterministic_answer(f, profile, master=master) is None


def test_a_known_question_without_data_is_not_guessed(
    profile: Profile, master: MasterResume
) -> None:
    unpaid = profile.model_copy(update={"salary_expectation": None})
    result = deterministic_answer(field("Salary expectations"), unpaid, master=master)
    assert result == Unanswered(
        field_key="#Salary expectations", reason="the profile has no salary expectation"
    )


@pytest.mark.parametrize(
    ("text", "posted"),
    [
        ("Salary: $130k\u2013$200k a year", "$130k - $200k a year"),
        ("pays $130k\u2013$200k a year", None),
        ("Pay: $45 to 55 per hour", "$45 - $55 per hour"),
        ("$45 to 55 per hour", None),
        ("Project budget: $500,000 - $900,000", None),
        ("Pay: $60/hr", None),
        ("Competitive pay and equity.", None),
    ],
)
def test_posted_pay_ranges(text: str, posted: str | None) -> None:
    assert posted_pay_range(text) == posted


def salary_answer(
    profile: Profile,
    master: MasterResume,
    label: str = "Desired salary",
    description: str | None = None,
    *,
    kind: FieldKind = "text",
    options: list[str] | None = None,
    help_text: str | None = None,
) -> Answer | Unanswered | None:
    f = field(label, kind, options).model_copy(update={"help_text": help_text})
    job = (
        JobContext(title="Engineer", company="Acme", description=description)
        if description is not None
        else None
    )
    return deterministic_answer(f, profile, master=master, job=job)


@pytest.mark.parametrize(
    ("description", "expected"),
    [
        ("Base pay ranges from ($90,000 - $120,000), depending on level.", "$105,000 - $120,000"),
        ("Salary: $90K-$120K", "$105,000 - $120,000"),
        ("Salary: $90k-120k", "$105,000 - $120,000"),
        ("Salary: $90-120K", "$105,000 - $120,000"),
        ("Salary: $91,500 \u2014 $120,000", "$106,000 - $120,000"),
        ("The pay range is $150-$180k per year", "$165,000 - $180,000 per year"),
        ("Compensation: $90,000 to $120,000 annually", "$105,000 - $120,000 annually"),
        ("Pay: $90,000 - $120,000\nKey Responsibilities", "$105,000 - $120,000"),
        ("Home office stipend $500 - $1,000. Salary: $90,000 - $120,000", "$105,000 - $120,000"),
        ("$5,000 - $10,000 signing bonus. Base pay $90,000 - $120,000", "$105,000 - $120,000"),
        (
            "Salary is competitive, with a signing bonus of $20,000 - $30,000. "
            "Pay range: $90,000 - $120,000.",
            "$105,000 - $120,000",
        ),
        ("Salary $90k - $120k, bonus $20k - $30k", "$105,000 - $120,000"),
    ],
)
def test_a_desired_salary_asks_for_the_upper_half_of_the_posted_pay(
    profile: Profile, master: MasterResume, description: str, expected: str
) -> None:
    result = salary_answer(profile, master, description=description)
    assert isinstance(result, Answer), result
    assert result.value == expected


@pytest.mark.parametrize(
    ("description", "figure"),
    [
        ("Salary: $90,000 - $120,000", ["110000"]),
        ("Salary: $100,000 - $140,000", ["120000"]),
        ("Pay: $40.00/hr - $50.00/hr", []),
        ("Wage: $18.50 - $22.75 an hour", []),
        (None, ["120000"]),
    ],
)
def test_a_desired_salary_carries_one_figure_never_below_the_minimum(
    profile: Profile, master: MasterResume, description: str | None, figure: list[str]
) -> None:
    result = salary_answer(profile, master, description=description)
    assert isinstance(result, Answer), result
    assert result.aliases == figure
    assert isinstance(result.value, str)
    assert " - " in result.value


@pytest.mark.parametrize(
    ("label", "help_text"),
    [
        (
            "What is your desired wage? (Salary or Hourly) Use whole numbers only (no commas or "
            "decimals). Round if needed.",
            None,
        ),
        ("Desired salary", "Please enter whole numbers only, no commas"),
        ("Expected salary (numbers only)", None),
        ("Desired salary", "Please do not include commas or decimals"),
        ("Desired salary", "Do not use commas"),
        ("Desired salary (don't use commas)", None),
    ],
)
@pytest.mark.parametrize(
    ("description", "figure"), [("Salary: $90,000 - $120,000", "110000"), (None, "120000")]
)
def test_a_salary_asking_for_whole_numbers_gets_one_figure(
    profile: Profile,
    master: MasterResume,
    *,
    label: str,
    help_text: str | None,
    description: str | None,
    figure: str,
) -> None:
    result = salary_answer(profile, master, label, description, help_text=help_text)
    assert isinstance(result, Answer), result
    assert result.value == figure
    # the answer is already the figure, so there is no alias left to list
    assert result.aliases == []


@pytest.mark.parametrize(
    ("label", "description", "figure"),
    [
        ("Desired salary", "Pay: $40.00/hr - $50.00/hr", "53"),
        ("Desired salary", "Pay: $60 - $81 per hour", "71"),
        ("Desired salary", "Wage: $18.50 - $22.75 an hour", "53"),
        ("Desired monthly salary", "Salary: $8,000 - $12,000 per month", "10000"),
        ("Desired monthly salary", "Salary: $6,000 - $9,000 per month", "9167"),
    ],
)
@pytest.mark.parametrize("ask", ["help", "label"])
def test_a_whole_number_salary_for_an_hourly_or_monthly_posting_is_one_figure_in_its_period(
    profile: Profile,
    master: MasterResume,
    *,
    label: str,
    description: str,
    figure: str,
    ask: str,
) -> None:
    if ask == "label":
        result = salary_answer(profile, master, f"{label} (whole numbers only)", description)
    else:
        result = salary_answer(profile, master, label, description, help_text="Whole numbers only")
    assert isinstance(result, Answer), result
    assert result.value == figure
    assert result.aliases == []


def test_a_salary_without_a_whole_number_ask_keeps_the_range(
    profile: Profile, master: MasterResume
) -> None:
    result = salary_answer(profile, master, "Desired salary", "Salary: $90,000 - $120,000")
    assert isinstance(result, Answer), result
    assert isinstance(result.value, str)
    assert " - " in result.value


@pytest.mark.parametrize(
    "label",
    [
        "Desired wage",
        "Wage expectations",
        "What is your desired wage? (Salary or Hourly)",
    ],
)
@pytest.mark.parametrize(
    ("description", "figure"),
    [("Salary: $90,000 - $120,000", ["110000"]), (None, ["120000"])],
)
def test_a_desired_wage_salary_or_hourly_is_a_desired_salary(
    profile: Profile, master: MasterResume, label: str, description: str | None, figure: list[str]
) -> None:
    result = salary_answer(profile, master, label, description)
    assert isinstance(result, Answer), result
    assert result.aliases == figure
    assert isinstance(result.value, str)
    assert " - " in result.value


@pytest.mark.parametrize(
    "label",
    [
        "Desired hourly salary",
        "Expected salary or compensation per month",
        "Desired monthly salary or stipend",
        "Desired hourly rate (wage or salary)",
        "Desired salary or pay rate (per hour)",
    ],
)
def test_a_desired_hourly_or_monthly_salary_stays_left_for_a_yearly_posting(
    profile: Profile, master: MasterResume, label: str
) -> None:
    result = salary_answer(profile, master, label, "Salary: $90,000 - $120,000")
    assert isinstance(result, Unanswered), result


def test_a_type_ahead_keeps_its_aliases_to_search_word_for_word(
    profile: Profile, master: MasterResume
) -> None:
    # A search box shows nothing until typed into, so only an alias may find the row.
    assert answer(field("State", "combobox"), profile, master).aliases == ["Ohio"]
    assert answer(field("State"), profile, master).aliases == ["Ohio"]
    listed = answer(field("State", "combobox", ["Ohio", "Oregon"]), profile, master)
    assert (listed.value, listed.aliases) == ("Ohio", [])


@pytest.mark.parametrize(
    ("description", "expected"),
    [
        ("Pay: $40.00/hr - $50.00/hr", "$45 - $50/hr"),
        ("Hourly rate: $40 - $50 per hour", "$45 - $50 per hour"),
        ("Pay: $45 to 55 per hour", "$50 - $55 per hour"),
        ("Wage: $18.50 - $22.75 an hour", "$20.63 - $22.75 an hour"),
    ],
)
def test_a_posted_hourly_range_stays_hourly(
    profile: Profile, master: MasterResume, description: str, expected: str
) -> None:
    for label in ("Desired salary", "Expected hourly rate"):
        result = salary_answer(profile, master, label, description)
        assert isinstance(result, Answer), result
        assert result.value == expected


@pytest.mark.parametrize(
    "description",
    [
        None,
        "Competitive pay and equity.",
        "Pay: $60/hr",
        # A dollar range no pay word names is a budget, a deal or a contract, not the pay.
        "$90,000 - $120,000",
        "$40 - $50/hr",
        "You will own project budgets of $500,000 - $900,000.",
        "Manage contracts worth $150,000 - $400,000 each.",
        "The salary is competitive. Budget: $50,000 - $80,000",
        "Relocation assistance of $5,000 - $10,000.",
        "Equity: $20,000 - $40,000 in RSUs",
        "We raised $10 - $20 million last year.",
        "Pay range: $2 - $3 million",
        "Salary: $90.000 - $120.000",
        "Salary: $100k - $400k",
        "Salary: $40,000 - $50,000 per hour",
    ],
)
def test_without_a_named_posted_range_a_salary_is_just_above_the_profile_floor(
    profile: Profile, master: MasterResume, description: str | None
) -> None:
    result = salary_answer(profile, master, "Salary expectations", description)
    assert isinstance(result, Answer), result
    assert result.value == "$120,000 - $125,000"


def test_the_floor_keeps_the_profile_currency(profile: Profile, master: MasterResume) -> None:
    cad = profile.model_copy(
        update={"salary_expectation": SalaryRange(min=90_000, max=100_000, currency="CAD")}
    )
    result = salary_answer(cad, master, "Expected compensation")
    assert isinstance(result, Answer), result
    assert result.value == "CAD 100,000 - CAD 105,000"


FLOOR = "$120,000 - $125,000"


@pytest.mark.parametrize(
    ("label", "description", "expected"),
    [
        # A unit Teky doesn't know, or none on a small figure, says nothing about the period.
        ("Desired hourly rate", "Pay: $500 - $650/day", None),
        ("Desired hourly rate", "Pay: $500 - $650 per day", None),
        ("Desired salary", "Pay: $500 - $650 per day", None),
        ("Desired hourly rate", "Instructors are paid $40 - $60 per class", None),
        ("Desired salary", "Instructors are paid $40 - $60 per class", FLOOR),
        ("Desired salary", "Pay: $40 - $60 per class", FLOOR),
        ("Desired hourly rate", "Drivers are paid $0.50 - $0.70 per mile", None),
        ("Desired hourly rate", "Pay: $25 - $30", None),
        ("Desired salary", "Pay: $25 - $30", FLOOR),
        # Pay as a verb doesn't name the employee's pay.
        ("Desired salary", "We pay $50 - $100 per month toward your gym membership.", FLOOR),
        ("Desired salary", "Commuter benefits paid at $100 - $200 per month.", FLOOR),
        ("Desired salary", "Our clients pay $20,000 - $50,000 per year for the platform.", FLOOR),
        ("Desired salary", "Salary: $5,000 - $6,000 per month", None),
        (
            "Desired monthly salary",
            "Salary: $5,000 - $6,000 per month",
            "$5,500 - $6,000 per month",
        ),
        ("Desired monthly salary", "Salary: $500 - $600 per month", None),
        ("Expected hourly rate", "Hourly rate: $5 - $6 per hour", None),
        ("Desired salary", "Pay: $500 - $650 daily", None),
    ],
)
def test_a_posted_range_on_an_unclear_or_other_scale_is_not_used(
    profile: Profile, master: MasterResume, label: str, description: str, expected: str | None
) -> None:
    result = salary_answer(profile, master, label, description)
    if expected is None:
        assert isinstance(result, Unanswered), result
    else:
        assert isinstance(result, Answer), result
        assert result.value == expected


@pytest.mark.parametrize(
    ("label", "description", "expected"),
    [
        ("Desired salary", "Salary: US$90,000 - US$120,000", "$105,000 - $120,000"),
        ("Desired salary", "Salary: \u00a350,000 - \u00a360,000", None),
        ("Desired salary", "Salary: \u20ac50,000 - \u20ac60,000", None),
        ("Desired salary", "Salary: $90,000 - $120,000 CAD", None),
        ("Desired salary", "Salary: CAD $90,000 - $120,000", None),
        ("Desired salary in EUR", None, None),
        ("Desired salary (\u00a3)", None, None),
    ],
)
def test_pay_in_another_currency_is_left(
    profile: Profile,
    master: MasterResume,
    label: str,
    description: str | None,
    expected: str | None,
) -> None:
    result = salary_answer(profile, master, label, description)
    if expected is None:
        assert isinstance(result, Unanswered), result
    else:
        assert isinstance(result, Answer), result
        assert result.value == expected


def test_a_rate_expectation_is_a_desired_salary(profile: Profile, master: MasterResume) -> None:
    result = salary_answer(profile, master, "What are your rate expectations?")
    assert isinstance(result, Answer), result
    assert result.value == FLOOR


@pytest.mark.parametrize(
    ("label", "kind", "options"),
    [
        ("This position pays $20 an hour. Is that acceptable?", "text", None),
        ("This position pays $20 an hour. Is that acceptable?", "radio", YES_NO),
        ("Remuneration", "text", None),
        ("CTC", "text", None),
        ("Expected earnings", "text", None),
    ],
)
def test_other_pay_wordings_are_claimed_and_left(
    profile: Profile, master: MasterResume, label: str, kind: FieldKind, options: list[str] | None
) -> None:
    result = salary_answer(profile, master, label, kind=kind, options=options)
    assert isinstance(result, Unanswered), result


@pytest.mark.parametrize("label", ["PayPal email", "Corporate email"])
def test_an_email_with_pay_letters_in_it_is_still_the_email(
    profile: Profile, master: MasterResume, label: str
) -> None:
    assert answer(field(label, "email"), profile, master).value == "jordan.rivera@example.com"


def test_a_blank_salary_notes_the_range_the_posting_lists(
    profile: Profile, master: MasterResume
) -> None:
    unpaid = profile.model_copy(update={"salary_expectation": None})
    description = "Base pay ranges from ($130,000 - $200,000), depending on level."
    assert salary_answer(unpaid, master, "Salary expectations", description) == Unanswered(
        field_key="#Salary expectations",
        reason="the profile has no salary expectation; the posting lists $130,000 - $200,000",
    )


@pytest.mark.parametrize(
    ("label", "help_text"),
    [
        ("What is your current salary?", None),
        ("Current salary", None),
        ("Previous salary", None),
        ("Prior compensation", None),
        ("Salary history", None),
        ("Most recent salary", None),
        ("Desired salary (current)", None),
        ("Expected salary (previous position)", None),
        ("Salary expectations [present role]", None),
        ("What are your salary expectations? Please also share your current salary.", None),
        ("Desired salary? And what do you earn now?", None),
        ("Desired salary", "Please enter your current base pay."),
        ("Expected salary; also your salary in the role you held most recently", None),
        ("Desired salary and latest drawn salary", None),
        ("Expected salary vs what you are paid today", None),
    ],
)
def test_current_or_past_pay_is_left_for_the_person(
    profile: Profile, master: MasterResume, label: str, help_text: str | None
) -> None:
    result = salary_answer(profile, master, label, "Pay: $90,000 - $120,000", help_text=help_text)
    assert result == Unanswered(
        field_key=field(label).key, reason="current or past pay is the person's to give"
    )


_NOT_DESIRED = "only a desired-salary question is filled in"


@pytest.mark.parametrize(
    ("label", "reason"),
    [
        ("Salary", None),
        ("Compensation", None),
        ("Pay rate", None),
        ("Salary range", None),
        ("What salary are you looking to make?", None),
        ("Is the salary range for this role acceptable to you?", None),
        (
            "Our target salary for this role is competitive. Please confirm this works for you.",
            _NOT_DESIRED,
        ),
        ("Target salary range: competitive. Please confirm this works for you.", _NOT_DESIRED),
        ("Target compensation for this role: 120 thousand. Please confirm.", None),
    ],
)
def test_a_pay_question_that_is_not_a_desired_salary_is_left(
    profile: Profile, master: MasterResume, label: str, reason: str | None
) -> None:
    result = salary_answer(profile, master, label, "Pay: $90,000 - $120,000")
    assert isinstance(result, Unanswered), result
    if reason:
        assert result.reason == reason


@pytest.mark.parametrize(
    "label",
    [
        "What is your target salary range for this role?",
        "Target salary",
        "What are your salary requirements?",
        "Please share your target base salary",
    ],
)
def test_a_target_salary_or_salary_requirements_ask_is_filled(
    profile: Profile, master: MasterResume, label: str
) -> None:
    result = salary_answer(profile, master, label, "Pay: $90,000 - $120,000")
    assert isinstance(result, Answer), result
    assert result.value == "$105,000 - $120,000"


@pytest.mark.parametrize(
    "label",
    [
        "Does the posted range of $90,000 - $120,000 meet your salary requirements?",
        "Do you have any salary requirements?",
        "Our target salary range for this role is $90,000 - $120,000. Is that acceptable?",
        "Does this meet your salary expectations?",
        "Is your desired salary within the posted range?",
        "Does your expected salary align with the posted range?",
        "1. Does the posted range meet your salary requirements?",
        "The target salary range for this role is $90,000 - $120,000. "
        "Is this within your expectations?",
        "Our target salary range is $90,000 - $120,000. Is this in line with your expectations?",
        "The target base salary for this position is $90,000 - $120,000. "
        "Are you comfortable with this range?",
        "The target compensation is $90,000 - $120,000. Would you accept an offer in this range?",
    ],
)
def test_a_yes_or_no_pay_question_is_left_for_the_person(
    profile: Profile, master: MasterResume, label: str
) -> None:
    result = salary_answer(profile, master, label, "Pay: $90,000 - $120,000")
    assert result == Unanswered(
        field_key=field(label).key, reason="a yes/no pay question is the person's to answer"
    )


@pytest.mark.parametrize(
    "label",
    [
        "This role has a target pay range of $90,000 - $120,000. "
        "Please confirm this works for you.",
        "Our target salary is $100,000. Please confirm this works for you.",
        "Target salary range: 90,000-120,000. Please confirm.",
        "Our target salary is 100k. Please confirm this works for you.",
        "Target pay range for this role is 90k - 120k; please indicate if this works",
        "The target salary range for this role is 90,000 - 120,000 USD. "
        "Please confirm this works for you.",
        "Target salary range: 90000 - 120000. Please confirm.",
    ],
)
def test_a_pay_question_that_states_its_own_figure_is_left_for_the_person(
    profile: Profile, master: MasterResume, label: str
) -> None:
    result = salary_answer(profile, master, label, "Pay: $90,000 - $120,000")
    assert result == Unanswered(
        field_key=field(label).key,
        reason="a pay question that states its own figure is the person's to answer",
    )


def test_a_target_hourly_rate_that_states_its_own_figure_is_left_for_the_person(
    profile: Profile, master: MasterResume
) -> None:
    label = "Target hourly rate: 45-55/hr. Please confirm this works."
    result = salary_answer(profile, master, label, "Pay: $45 - $55 per hour")
    assert result == Unanswered(
        field_key=field(label).key,
        reason="a pay question that states its own figure is the person's to answer",
    )


@pytest.mark.parametrize(
    "label",
    [
        "Desired salary (e.g. 85,000)",
        "What is your desired salary? (e.g. 90k)",
        "Desired salary (e.g., 85000)",
        "Target salary range (USD)",
    ],
)
def test_a_desired_salary_ask_with_a_format_hint_is_filled(
    profile: Profile, master: MasterResume, label: str
) -> None:
    result = salary_answer(profile, master, label, "Pay: $90,000 - $120,000")
    assert isinstance(result, Answer), result
    assert result.value == "$105,000 - $120,000"


@pytest.mark.parametrize(
    "label",
    [
        "Desired salary range (min - max)",
        "Expected salary (minimum and maximum)",
    ],
)
def test_a_desired_range_ask_naming_min_and_max_is_filled(
    profile: Profile, master: MasterResume, label: str
) -> None:
    result = salary_answer(profile, master, label, "Pay: $90,000 - $120,000")
    assert isinstance(result, Answer), result
    assert result.value == "$105,000 - $120,000"


@pytest.mark.parametrize(
    "label",
    [
        "Minimum desired salary",
        "What is the minimum salary you would accept?",
        "Lowest expected salary",
        "Desired salary (at least)",
        "What is the least compensation you would accept?",
    ],
)
def test_a_minimum_salary_ask_is_left_for_the_person(
    profile: Profile, master: MasterResume, label: str
) -> None:
    result = salary_answer(profile, master, label, "Pay: $90,000 - $120,000")
    assert result == Unanswered(
        field_key=field(label).key,
        reason="the lowest pay the person would take is theirs to give",
    )


@pytest.mark.parametrize(
    "label",
    [
        "Is there anything else you would like to make us aware of?",
        "What do you expect to earn from this internship in skills?",
        "Typing rate requirements are 60 wpm. Can you meet this?",
        "Target rate: 60 words per minute",
    ],
)
def test_a_question_that_only_sounds_like_pay_is_not_claimed(
    profile: Profile, master: MasterResume, label: str
) -> None:
    assert salary_answer(profile, master, label, "Salary: $90,000 - $120,000") is None


@pytest.mark.parametrize(
    ("kind", "options"),
    [
        ("select", ["Under $100,000", "$100,000 - $140,000", "$140,000+"]),
        ("radio", ["$100k - $120k", "$120k - $140k"]),
        ("checkbox", ["Open to discussion"]),
    ],
)
def test_a_salary_question_with_options_is_left(
    profile: Profile, master: MasterResume, kind: FieldKind, options: list[str]
) -> None:
    result = salary_answer(
        profile, master, "Desired salary", "Salary: $90,000 - $120,000", kind=kind, options=options
    )
    assert isinstance(result, Unanswered), result


@pytest.mark.parametrize(
    ("label", "description"),
    [
        ("Desired hourly rate", "Salary: $90,000 - $120,000"),
        ("Desired hourly rate", None),
        ("Expected annual salary", "Pay: $40 - $50 per hour"),
    ],
)
def test_a_salary_question_for_another_period_is_left(
    profile: Profile, master: MasterResume, label: str, description: str | None
) -> None:
    assert isinstance(salary_answer(profile, master, label, description), Unanswered)


def test_a_fact_missing_from_the_options_is_unanswered(
    profile: Profile, master: MasterResume
) -> None:
    result = deterministic_answer(
        field("Country", "select", ["Canada", "Mexico"]), profile, master=master
    )
    assert isinstance(result, Unanswered)
    assert "not one of the options" in result.reason


@pytest.mark.parametrize(
    ("label", "kind", "options", "expected"),
    [
        (
            "How did you hear about this job?",
            "combobox",
            ["LinkedIn", "Company careers page"],
            "Company careers page",
        ),
        ("How did you hear about us?", "text", None, "Company careers page"),
        ("Have you ever been employed by Acme before?", "radio", YES_NO, "No"),
        ("Are you 18 years of age or older?", "select", YES_NO, "Yes"),
        ("Pronouns", "text", None, "they/them"),
    ],
)
def test_answer_bank(
    profile: Profile, label: str, kind: FieldKind, options: list[str] | None, expected: str
) -> None:
    result = bank_answer(field(label, kind, options), profile.answer_bank)
    assert result is not None
    assert (result.value, result.source) == (expected, "answer_bank")
    assert result.confidence >= 0.86


@pytest.mark.parametrize(
    ("label", "kind", "options"),
    [
        ("Why do you want to work here?", "textarea", None),
        ("Are you a veteran?", "radio", YES_NO),
        ("How did you hear about this job?", "select", ["LinkedIn", "Referral"]),
        (
            "Tell us about a specific problem you encountered while building or modifying "
            "software. What were you trying to accomplish, how did you investigate the problem, "
            "and how did you verify that your solution worked? Be clear about your own "
            "contribution. (200 words max)",
            "textarea",
            None,
        ),
        (
            "Why are you excited about this role, what would you want to build in your first "
            "six months, and how did you hear about us? Please answer in 150-300 words.",
            "textarea",
            None,
        ),
    ],
)
def test_answer_bank_misses(
    profile: Profile, label: str, kind: FieldKind, options: list[str] | None
) -> None:
    assert bank_answer(field(label, kind, options), profile.answer_bank) is None


LONG_LANGUAGE_QUESTION = (
    "If you were to join us for a technical interview, what is your preferred coding language "
    "when answering general coding questions? You may interview in any of the 7 coding language "
    "options listed below:"
)


@pytest.mark.parametrize(
    ("kind", "options", "expected"),
    [
        ("select", ["C++", "Java", "Python 3", "JavaScript", "Go"], "Python 3"),
        ("combobox", None, "Python"),
    ],
)
def test_a_long_question_quoting_a_saved_wording_gets_its_answer(
    kind: FieldKind, options: list[str] | None, expected: str
) -> None:
    bank = [BankAnswer(patterns=["Preferred coding language"], answer="Python")]
    result = bank_answer(field(LONG_LANGUAGE_QUESTION, kind, options), bank)
    assert result is not None
    assert (result.value, result.source) == (expected, "answer_bank")
    assert result.confidence >= 0.86


def test_a_long_question_quoting_a_saved_wording_needs_the_option_too() -> None:
    bank = [BankAnswer(patterns=["Preferred coding language"], answer="Python")]
    options = ["C++", "Java", "Go"]
    assert bank_answer(field(LONG_LANGUAGE_QUESTION, "select", options), bank) is None


@pytest.mark.parametrize(
    "entry",
    [
        BankAnswer(patterns=["Have you ever been employed by us"], answer="No", kind="yes_no"),
        BankAnswer(patterns=["Have you ever been employed by us"], answer="No"),
    ],
)
def test_a_long_question_quoting_a_yes_no_wording_is_left(entry: BankAnswer) -> None:
    label = (
        "Have you ever been employed by us, or by any of our subsidiaries or contractors, "
        "in any capacity during the last ten years including internships?"
    )
    assert bank_answer(field(label, "radio", YES_NO), [entry]) is None


@pytest.mark.parametrize("reverse", [False, True])
def test_a_long_question_quoting_two_saved_wordings_gets_the_closer_one(reverse: bool) -> None:
    bank = [
        BankAnswer(patterns=["Preferred coding language"], answer="Python"),
        BankAnswer(patterns=["Preferred coding language for frontend work"], answer="TypeScript"),
    ]
    label = (
        "So we can plan your interview, what is your preferred coding language for frontend "
        "work? Any of the languages below is fine."
    )
    result = bank_answer(field(label, "combobox"), bank[::-1] if reverse else bank)
    assert result is not None
    assert result.value == "TypeScript"


@pytest.mark.parametrize(
    "label",
    [
        "Other than your preferred coding language, which language would you choose for this "
        "interview?",
        "Besides your preferred coding language, which other language could you interview in?",
        "Apart from your preferred coding language, what else do you know?",
        "What is your least preferred coding language for interviews like this one?",
        "Which is not your preferred coding language among the options listed below?",
        "Except for your preferred coding language, which language would you choose here?",
        "Which language isn't your preferred coding language among the options listed below?",
        "Which is not their preferred coding language among the options listed below?",
        "Which is NOT the most preferred coding language among the options listed below?",
        # Another saved wording fits these, but the qualified one still blocks the entry.
        "Which language do you code in, other than your preferred coding language?",
        "Coding language preference besides your preferred coding language",
        "Aside from your preferred coding language, which language would you choose for this "
        "interview?",
        "Instead of your preferred coding language, which language would you choose for this "
        "interview?",
        "Which language would you pick here if you don't have a preferred coding language at all?",
        # A long qualifier clause in front still reaches the wording.
        "Other than Python or Java, what is your preferred coding language?",
        "Besides the languages listed on your resume, what is your preferred coding language?",
        "Excluding Python and Java, what is your preferred coding language?",
    ],
)
def test_a_long_question_qualifying_a_quoted_wording_is_left(label: str) -> None:
    bank = [
        BankAnswer(
            patterns=[
                "Preferred coding language",
                "Which language do you code in",
                "Coding language preference",
            ],
            answer="Python",
        )
    ]
    assert bank_answer(field(label, "combobox"), bank) is None


@pytest.mark.parametrize(
    "label",
    [
        "Which is not your preferred language for coding?",
        "What is your least preferred language for coding?",
        "Preferred coding language (other than English)",
        "Second preferred coding language",
        "Next preferred coding language",
        "Alternate preferred coding language",
        "Backup preferred coding language",
        "Second most preferred coding language",
        "Next most preferred coding language",
        "Your secondary preferred coding language",
        "Preferred coding language, excluding Python",
        "Which do you use if you don't have a preferred coding language?",
    ],
)
def test_a_reordered_or_appended_qualifier_blocks_a_saved_wording(label: str) -> None:
    bank = [BankAnswer(patterns=["Preferred coding language"], answer="Python")]
    assert bank_answer(field(label, "combobox"), bank) is None


@pytest.mark.parametrize(
    "label",
    [
        "Preferred language for coding",
        "What is your preferred coding language? We will schedule the interview next week",
    ],
)
def test_a_qualifier_word_away_from_the_saved_wording_still_matches(label: str) -> None:
    bank = [BankAnswer(patterns=["Preferred coding language"], answer="Python")]
    result = bank_answer(field(label, "combobox"), bank)
    assert result is not None
    assert result.value == "Python"


def test_a_next_month_away_from_a_yes_no_wording_still_matches() -> None:
    bank = [BankAnswer(patterns=["Willing to work on-site"], answer="Yes", kind="yes_no")]
    label = "Are you willing to work on-site starting next month?"
    result = bank_answer(field(label, "radio", ["Yes", "No"]), bank)
    assert result is not None
    assert result.value == "Yes"


def test_a_qualifier_word_that_is_part_of_the_saved_wording_still_matches() -> None:
    bank = [BankAnswer(patterns=["Backup contact email"], answer="a@example.com")]
    result = bank_answer(field("Backup contact email"), bank)
    assert result is not None
    assert result.value == "a@example.com"


def test_at_least_before_a_yes_no_wording_still_matches() -> None:
    bank = [BankAnswer(patterns=["Willing to work on-site"], answer="Yes", kind="yes_no")]
    label = "At least 3 days a week, are you willing to work on-site?"
    result = bank_answer(field(label, "radio", ["Yes", "No"]), bank)
    assert result is not None
    assert result.value == "Yes"


@pytest.mark.parametrize(
    "label",
    [
        "Are you not sure? Preferred coding language",
        "Preferred coding language, if you are not sure pick one",
        "Not sure? Pick your preferred coding language",
        "Are you not sure yet? Preferred coding language for the interview we will plan for you "
        "next week, from the list below",
    ],
)
def test_a_not_elsewhere_in_a_short_label_still_matches(label: str) -> None:
    bank = [BankAnswer(patterns=["Preferred coding language"], answer="Python")]
    result = bank_answer(field(label, "combobox"), bank)
    assert result is not None
    assert result.value == "Python"


@pytest.mark.parametrize("reverse", [False, True])
def test_a_tie_between_quoted_wordings_uses_the_matched_pattern(reverse: bool) -> None:
    bank = [
        BankAnswer(
            patterns=[
                "Preferred coding language",
                "So we can plan your interview what is your favourite snack below",
            ],
            answer="Python",
        ),
        BankAnswer(patterns=["Preferred coding language for frontend work"], answer="TypeScript"),
    ]
    label = (
        "So we can plan your interview, what is your preferred coding language for frontend "
        "work? Any of the languages below is fine."
    )
    result = bank_answer(field(label, "combobox"), bank[::-1] if reverse else bank)
    assert result is not None
    assert result.value == "TypeScript"


def test_a_long_question_quoting_a_short_saved_wording_is_left() -> None:
    bank = [BankAnswer(patterns=["Coding language"], answer="Python")]
    assert bank_answer(field(LONG_LANGUAGE_QUESTION, "combobox"), bank) is None


@pytest.mark.parametrize(
    ("options", "candidates", "expected"),
    [
        (["Yes", "No"], ["No"], "No"),
        (["Not sure", "No"], ["No"], "No"),
        (["No, I don't", "Yes, I do"], ["Yes"], "Yes, I do"),
        (["No, but later", "No, never", "Yes"], ["No"], None),
        (["United States of America", "Canada"], ["United States"], "United States of America"),
        (["Unted States", "Canada"], ["United States"], "Unted States"),
        (["Canada"], ["United States"], None),
    ],
)
def test_pick_option(options: list[str], candidates: list[str], expected: str | None) -> None:
    assert pick_option(options, candidates) == expected


def test_a_phones_other_boxes_never_get_the_number(profile: Profile, master: MasterResume) -> None:
    # As CVS's Workday asks: the number, its extension, its country code and its device type.
    assert answer(field("Phone Number"), profile, master).value == profile.phone
    extension = deterministic_answer(field("Phone Extension"), profile, master=master)
    assert isinstance(extension, Unanswered), extension
    code = field("Country Phone Code", "combobox", ["Canada (+1)", "United States of America (+1)"])
    assert answer(code, profile, master).value == "United States of America (+1)"
    device = field("Phone Device Type", "combobox", ["Home", "Mobile", "Work"])
    assert answer(device, profile, master).value == "Mobile"
    # A code box Teky couldn't read the choices of is typed into, so it gets the country too.
    assert answer(field("Country Phone Code", "combobox"), profile, master).value != profile.phone
    # Abbott's words for it.
    abbott = field("Country / Territory Phone Code", "combobox")
    assert answer(abbott, profile, master).value != profile.phone
    # Genpact's, with the picker's options unread.
    genpact = field("Country/Region Phone Code*", "combobox")
    assert answer(genpact, profile, master).value != profile.phone


def test_a_personal_mobile_device_type_is_his_cell(profile: Profile, master: MasterResume) -> None:
    # Workday tenants that spell the choices "Personal X" (the number is his own cell).
    for options, expected in (
        (["Select One", "Personal Landline", "Personal Mobile"], "Personal Mobile"),
        (["Select One", "Personal Landline", "Personal Cell"], "Personal Cell"),
        (["Home", "Cellular", "Work"], "Cellular"),
        (["Home", "Work Mobile", "Personal Mobile"], "Personal Mobile"),
    ):
        device = field("Phone Device Type", "combobox", options)
        assert answer(device, profile, master).value == expected
    # A work or business mobile is not his own cell.
    for options in (["Home", "Business Mobile"], ["Home", "Work Mobile"]):
        device = field("Phone Device Type", "combobox", options)
        result = deterministic_answer(device, profile, master=master)
        assert isinstance(result, Unanswered), result


def test_a_county_is_never_inferred_from_the_address(
    profile: Profile, master: MasterResume
) -> None:
    # The profile holds a city and ZIP, not a county, and a guess would be a claim about him.
    for county in (field("County"), field("County", "combobox", ["A County", "B County"])):
        result = deterministic_answer(county, profile, master=master)
        assert isinstance(result, Unanswered), result
        assert "county" in result.reason
    country = field("Country", "combobox", ["United States of America"])
    assert answer(country, profile, master).value == "United States of America"


def with_bank(profile: Profile, *entries: BankAnswer) -> Profile:
    return profile.model_copy(update={"answer_bank": list(entries)})


PROCUREMENT = (
    "Have you been involved in procurement or contract award activities involving Acme as a "
    "government employee or official?"
)
NEVER_GOVERNMENT = BankAnswer(
    patterns=[
        "Have you ever been employed by a federal, state or local government entity "
        "(e.g., Military, Civil Service, VA Hospital)?"
    ],
    answer="No",
    kind="yes_no",
)


def procurement_field(label: str = PROCUREMENT, options: list[str] | None = None) -> FormField:
    # The real scan: react-select keeps its rows out of the page until the menu opens.
    kind: FieldKind = "radio" if options else "combobox"
    return FormField(
        key="#question_13283200007", label=label, kind=kind, options=options or [], required=True
    )


def needs_human_llm(f: FormField) -> FakeLLM:
    reply = DraftAnswer(field_key=f.key, value=NEEDS_HUMAN, confidence=0.9, rationale="")
    return FakeLLM({"DraftAnswers": [DraftAnswers(answers=[reply])]})


async def test_government_procurement_follows_saved_never_government_employee(
    profile: Profile, master: MasterResume
) -> None:
    saved = with_bank(profile, NEVER_GOVERNMENT)
    sheet = await map_answers([procurement_field()], saved, master=master, llm=FakeLLM())
    (result,) = sheet.answers
    assert (result.value, result.source, result.only_among) == ("No", "answer_bank", YES_NO)
    assert not sheet.unanswered


@pytest.mark.parametrize(
    "pattern",
    [
        "Have you ever been employed by a federal, state or local government entity "
        "(e.g., Military, Civil Service, VA Hospital)?",
        "Have you ever been employed by a federal, state or local government entity "
        "(e.g. Military)?",
        "Have you ever been employed by a federal, state or local government entity?",
    ],
)
async def test_government_procurement_follows_a_saved_wording_with_examples(
    profile: Profile, master: MasterResume, pattern: str
) -> None:
    sheet = await map_answers(
        [procurement_field()],
        with_bank(profile, saved_no(pattern)),
        master=master,
        llm=FakeLLM(),
    )
    assert [(a.value, a.source) for a in sheet.answers] == [("No", "answer_bank")]
    assert not sheet.unanswered


async def test_government_procurement_follows_the_worked_for_wording(
    profile: Profile, master: MasterResume
) -> None:
    worked = BankAnswer(
        patterns=["Have you ever worked for a government agency?"], answer="No", kind="yes_no"
    )
    sheet = await map_answers(
        [procurement_field()], with_bank(profile, worked), master=master, llm=FakeLLM()
    )
    assert [a.value for a in sheet.answers] == ["No"]


async def test_government_procurement_radio_picks_the_no_option(
    profile: Profile, master: MasterResume
) -> None:
    saved = with_bank(profile, NEVER_GOVERNMENT)
    sheet = await map_answers(
        [procurement_field(options=YES_NO)], saved, master=master, llm=FakeLLM()
    )
    (result,) = sheet.answers
    assert (result.value, result.only_among) == ("No", [])


@pytest.mark.parametrize(
    "entries",
    [
        [],
        [NEVER_GOVERNMENT.model_copy(update={"answer": "Yes"})],
        [NEVER_GOVERNMENT.model_copy(update={"kind": "text"})],
        [BankAnswer(patterns=["Have you ever worked for a company?"], answer="No", kind="yes_no")],
        # Only a No to the present, or a recent stretch, can't settle "former".
        [
            BankAnswer(
                patterns=["Are you currently employed by a government agency?"],
                answer="No",
                kind="yes_no",
            )
        ],
    ],
)
async def test_government_role_stays_a_stop_without_a_saved_no(
    profile: Profile, master: MasterResume, entries: list[BankAnswer]
) -> None:
    saved = with_bank(profile, *entries)
    f = procurement_field()
    sheet = await map_answers([f], saved, master=master, llm=needs_human_llm(f))
    assert not sheet.answers
    assert len(sheet.unanswered) == 1


def saved_no(pattern: str) -> BankAnswer:
    return BankAnswer(patterns=[pattern], answer="No", kind="yes_no")


@pytest.mark.parametrize(
    "pattern",
    [
        # A window, the present only, or someone other than him: none says never, himself.
        "Have you been employed by a government agency in the previous 24 months?",
        "Have you ever been employed by a government agency in the prior two years?",
        "Have you ever worked for a government agency during the 2 years before applying?",
        "Have you ever been employed by a government agency before 2020?",
        "Have you ever been employed by a government agency in 2023?",
        "Are you employed by a government agency?",
        "Have you ever worked for a non-government organization (NGO)?",
        "Have you ever worked for a nongovernmental organization?",
        "Have you ever been employed by a government contractor?",
        "Have you ever been employed by a company that does business with the government?",
        "Have either of your parents ever worked for the government?",
        "Has anyone in your household been employed by a government agency?",
    ],
)
async def test_government_role_needs_a_saved_no_to_ever_himself(
    profile: Profile, master: MasterResume, pattern: str
) -> None:
    f = procurement_field()
    sheet = await map_answers(
        [f], with_bank(profile, saved_no(pattern)), master=master, llm=needs_human_llm(f)
    )
    assert not sheet.answers
    assert len(sheet.unanswered) == 1


@pytest.mark.parametrize(
    "pattern",
    [
        "Have you ever been employed by a state government?",
        "Have you ever been employed by a state or local government entity?",
        "Have you ever been employed by a federal government agency?",
        "Have you ever worked for the U.S. government?",
        "Have you ever worked for the government of Canada?",
        "Have you ever been employed by the government of another country?",
        "Have you ever worked for another country's government?",
        "Have you ever been employed by a government-owned company?",
        "Have you ever worked for a government-owned or government-controlled entity?",
        "Have you ever been employed by a federal, state or local government entity (e.g., "
        "Military) in the last 5 years?",
        "Have you ever been employed by a federal, state or local government entity (excluding "
        "military)?",
        "Have you ever been employed by a federal, state or local government entity (i.e., "
        "federal)?",
        "Have you ever been employed by a government entity (eg within the past 12 months)?",
        "Have you ever been employed by a government entity (e.g. other than the US)?",
    ],
)
async def test_government_role_narrower_saved_no_stays_a_stop(
    profile: Profile, master: MasterResume, pattern: str
) -> None:
    f = procurement_field()
    sheet = await map_answers(
        [f], with_bank(profile, saved_no(pattern)), master=master, llm=needs_human_llm(f)
    )
    assert not sheet.answers
    assert len(sheet.unanswered) == 1


async def test_government_role_stays_a_stop_when_a_saved_yes_contradicts(
    profile: Profile, master: MasterResume
) -> None:
    worked = BankAnswer(
        patterns=["Have you ever worked for a government agency?"], answer="Yes", kind="yes_no"
    )
    f = procurement_field()
    sheet = await map_answers(
        [f], with_bank(profile, worked, NEVER_GOVERNMENT), master=master, llm=needs_human_llm(f)
    )
    assert not sheet.answers
    assert len(sheet.unanswered) == 1


@pytest.mark.parametrize(
    "yes",
    [
        # How review keeps a Yes picked on a Yes/No menu.
        remember(
            [], "Are you a current or former government employee?", "Yes", "choice", "Other Co"
        )[0],
        BankAnswer(patterns=[PROCUREMENT], answer="Yes"),
        BankAnswer(patterns=["Have you ever served in a government role?"], answer="Yes, briefly"),
    ],
)
async def test_government_role_stays_a_stop_when_a_yes_of_any_kind_contradicts(
    profile: Profile, master: MasterResume, yes: BankAnswer
) -> None:
    f = procurement_field()
    sheet = await map_answers(
        [f], with_bank(profile, NEVER_GOVERNMENT, yes), master=master, llm=needs_human_llm(f)
    )
    assert "No" not in [a.value for a in sheet.answers]


async def test_government_role_quotes_the_wording_that_matched(
    profile: Profile, master: MasterResume
) -> None:
    entry = BankAnswer(
        patterns=[
            "Are you currently employed by the government?",
            "Have you ever been employed by a government entity?",
        ],
        answer="No",
        kind="yes_no",
    )
    sheet = await map_answers(
        [procurement_field()], with_bank(profile, entry), master=master, llm=FakeLLM()
    )
    (result,) = sheet.answers
    assert "ever been employed" in result.rationale
    assert "currently" not in result.rationale


async def test_government_role_leaves_his_own_answer_to_that_question(
    profile: Profile, master: MasterResume
) -> None:
    own = BankAnswer(patterns=[PROCUREMENT], answer="Yes", kind="yes_no", strict=True)
    sheet = await map_answers(
        [procurement_field(options=YES_NO)],
        with_bank(profile, own, NEVER_GOVERNMENT),
        master=master,
        llm=FakeLLM(),
    )
    assert [a.value for a in sheet.answers] == ["Yes"]


async def test_government_role_family_named_in_the_help_text_stays_a_stop(
    profile: Profile, master: MasterResume
) -> None:
    f = procurement_field().model_copy(
        update={
            "help_text": "Answer Yes if you or any of your immediate family members has been "
            "involved."
        }
    )
    sheet = await map_answers(
        [f], with_bank(profile, NEVER_GOVERNMENT), master=master, llm=needs_human_llm(f)
    )
    assert not sheet.answers
    assert len(sheet.unanswered) == 1


async def test_government_role_reads_the_fixture_help_text(
    profile: Profile, master: MasterResume
) -> None:
    f = procurement_field().model_copy(
        update={
            "help_text": "To ensure compliance with laws on hiring government employees, please "
            "let us know if you have a potential conflict of interest."
        }
    )
    sheet = await map_answers(
        [f], with_bank(profile, NEVER_GOVERNMENT), master=master, llm=FakeLLM()
    )
    assert [a.value for a in sheet.answers] == ["No"]


@pytest.mark.parametrize(
    "label",
    [
        "Have you been involved in procurement as a relative of a government employee?",
        "Are you a current or former foreign government official?",
        "Have you been a government official involved in procurement for Acme?",
        "Have you acted as a government employee in a role that excluded Acme from bidding?",
        "Have you worked on Acme contracts as a government employee, or does a family member?",
        "Have you or your domestic partner been involved in procurement involving Acme as a "
        "government employee or official?",
        "Have you or your significant other worked on Acme contracts as a government employee?",
        "Have you or your parents, siblings or children worked on Acme contracts as a "
        "government employee?",
        "Have you or anyone with whom you have a close personal relationship worked on Acme "
        "contracts as a government employee?",
        "Have you, or has anyone you live with, served as a government employee?",
        "Are you willing to work as a government employee?",
        "Are you interested in serving as a government employee?",
        "Are you able to start as a government employee?",
        "Have you never worked as a government employee?",
        "Have you served as a government employee, officer or director of Acme?",
        "Have you worked with Acme as a government employee, elected official or appointee?",
    ],
)
async def test_government_role_other_wordings_stay_a_stop(
    profile: Profile, master: MasterResume, label: str
) -> None:
    saved = with_bank(profile, NEVER_GOVERNMENT)
    f = procurement_field(label)
    sheet = await map_answers([f], saved, master=master, llm=needs_human_llm(f))
    assert not sheet.answers
    assert len(sheet.unanswered) == 1


@pytest.mark.parametrize(
    "county",
    [
        field("County"),
        field("County of residence"),
        field("In which county do you currently reside?"),
        field("What county do you live in?"),
        field("County of residence (as listed on your ID)"),
        field("County (current home address)"),
        field("County", "combobox", ["A County", "B County"]),
        field("Select your county"),
        field("County/Parish"),
        field("Mailing address county"),
        field("Please state the county you live in"),
        field("State the county where you reside"),
        field("Please state your county"),
        field("State your county"),
        field("State your home county"),
    ],
)
async def test_a_saved_county_fills_a_residence_question(
    profile: Profile, master: MasterResume, county: FormField
) -> None:
    saved = with_bank(profile, BankAnswer(patterns=["County"], answer="A County"))
    sheet = await map_answers([county], saved, master=master, llm=FakeLLM())
    assert [(a.value, a.source) for a in sheet.answers] == [("A County", "answer_bank")]


@pytest.mark.parametrize(
    "label",
    [
        "Which county would you prefer to work in?",
        "Preferred County",
        "Which county is the office located in?",
        "County where you would like to work",
        "City/County",
        # Another time or another person's home.
        "Previous county of residence",
        "Prior county of residence",
        "Spouse's county of residence",
        "Emergency contact county of residence",
        "County of residence of your reference",
        "County of residence after relocation",
        "If relocating, which county will you live in?",
        "Which county do you plan to live in?",
        "What county will you be residing in?",
        "County you resided in at the time of the incident",
        "County in which you resided at age 18",
        # The job's county, not where he lives.
        "Reside in the county in which you are applying?",
        "Currently reside in the county you are applying to?",
        "Live in the county that this posting serves?",
        "Do you live in the county you are applying to?",
        "Resident of the county in which the position is located?",
        "How long have you been a resident of the county where the position is located?",
        "How long have you resided in the county where the position is located?",
        "Tell us how much time you have lived in the county where the position is located",
        "How many years have you been a resident of the county in which the position is located?",
        "Tell us if you live in the county where the position is located",
        "Tell us whether you reside in the county you are applying to",
        "State the county",
        "State which county",
        # Boilerplate job words still stop: a fill could be the job's county.
        "Which county do you live in? (Required to apply)",
        "What county do you currently reside in? We serve all counties.",
        # Where he lives, but the job is in the question too.
        "Indicate the county in which you reside for this position",
        "Please list the county you currently reside in (this position requires county residency)",
        "Please enter the county you live in if applying to a county position",
        "The county where you reside, if applying for a county position",
        "Enter the county you reside in. Preference given to residents of the county the position "
        "serves.",
        "Name the county in which you reside; residents of the county where the job is located get "
        "preference",
    ],
)
async def test_a_preferred_county_question_stops_even_with_his_saved_county(
    profile: Profile, master: MasterResume, label: str
) -> None:
    saved = with_bank(profile, BankAnswer(patterns=["County"], answer="A County"))
    llm = FakeLLM()
    sheet = await map_answers([field(label)], saved, master=master, llm=llm)
    assert llm.calls == []
    assert sheet.answers == []
    [missing] = sheet.unanswered
    assert "county" in missing.reason
    assert "where you live" not in missing.reason


@pytest.mark.parametrize(
    "label",
    [
        "Number of years living in the county where you reside",
        "How many years have you resided in the county you live in?",
        "City and county where you live",
        "Which state and county do you live in?",
        "City, state and county where you live",
        "Live in Fairview County? (Y/N)",
        "Current mailing address (street, city, county, state, zip)",
        "Months living in the county where you reside",
        "In what year did you begin living in your current county?",
        "Length of residence in your county",
        "Duration of residence in current county",
        "Live in Fairview County? Yes/No",
        "Currently reside in Fairview County?",
        "Township and county where you live",
        "Full home address including county",
        "Live in the county?",
        "Reside within the county limits?",
        "Please state the county and state you live in",
    ],
)
async def test_a_county_question_asking_more_than_the_county_stops(
    profile: Profile, master: MasterResume, label: str
) -> None:
    saved = with_bank(profile, BankAnswer(patterns=["County"], answer="A County"))
    llm = FakeLLM()
    sheet = await map_answers([field(label)], saved, master=master, llm=llm)
    assert llm.calls == []
    assert sheet.answers == []
    [missing] = sheet.unanswered
    assert missing.reason == "this asks for more than the county he lives in"


async def test_his_answer_to_one_exact_wording_asking_more_than_the_county_fills_it_again(
    profile: Profile, master: MasterResume
) -> None:
    asked = "Number of years living in the county where you reside"
    saved = with_bank(profile, BankAnswer(patterns=[asked], answer="4", strict=True))
    sheet = await map_answers([field(asked)], saved, master=master, llm=FakeLLM())
    assert [(a.value, a.source) for a in sheet.answers] == [("4", "answer_bank")]
    other = field("Number of months living in the county where you reside")
    sheet = await map_answers([other], saved, master=master, llm=FakeLLM())
    assert sheet.answers == []


async def test_a_saved_county_missing_from_the_options_says_so(
    profile: Profile, master: MasterResume
) -> None:
    saved = with_bank(profile, BankAnswer(patterns=["County"], answer="A County"))
    for label in ("County", "County of residence", "Which county do you live in?"):
        county = field(label, "combobox", ["B County", "C County"])
        sheet = await map_answers([county], saved, master=master, llm=FakeLLM())
        assert sheet.answers == []
        [missing] = sheet.unanswered
        assert missing.reason == "his saved county isn't one of the options", label


async def test_his_answer_to_one_exact_county_wording_fills_it_again(
    profile: Profile, master: MasterResume
) -> None:
    asked = "Which county would you prefer to work in?"
    saved = with_bank(profile, BankAnswer(patterns=[asked], answer="B County", strict=True))
    sheet = await map_answers([field(asked)], saved, master=master, llm=FakeLLM())
    assert [(a.value, a.source) for a in sheet.answers] == [("B County", "answer_bank")]
    other = field("Which county would you prefer to live in?")
    sheet = await map_answers([other], saved, master=master, llm=FakeLLM())
    assert sheet.answers == []


async def test_a_saved_preferred_county_never_fills_a_residence_question(
    profile: Profile, master: MasterResume
) -> None:
    saved = with_bank(profile, BankAnswer(patterns=["Preferred county"], answer="B County"))
    sheet = await map_answers([field("County")], saved, master=master, llm=FakeLLM())
    assert sheet.answers == []
    [missing] = sheet.unanswered
    assert "county" in missing.reason


async def test_a_saved_country_answer_never_fills_county(
    profile: Profile, master: MasterResume
) -> None:
    # "country" scores 92 against "county" in the fuzzy match.
    for saved_label, asked in (
        ("Country", "County"),
        ("Country of residence", "County of residence"),
    ):
        saved = with_bank(profile, BankAnswer(patterns=[saved_label], answer="United States"))
        sheet = await map_answers([field(asked)], saved, master=master)
        assert sheet.answers == []
        [missing] = sheet.unanswered
        assert "county" in missing.reason


@pytest.mark.parametrize(
    "label",
    [
        "In which county do you currently reside?",
        "What county do you live in?",
        "County of residence (as listed on your ID)",
        "Select your county",
        "County/Parish",
    ],
)
async def test_a_long_county_question_stops_before_the_model(
    profile: Profile, master: MasterResume, label: str
) -> None:
    llm = FakeLLM()
    sheet = await map_answers([field(label)], profile, master=master, llm=llm)
    assert llm.calls == []
    [missing] = sheet.unanswered
    assert "county" in missing.reason


@pytest.mark.parametrize(
    "label",
    [
        "Why do you want to live in the county you are applying to?",
        "Describe why you want to live in the county where this position is located",
        "Explain how living in the county where you will work benefits you",
        "Tell us why you live in the county you are applying to",
        "How would living in the county you are applying to help you?",
        "Tell us how much you value living in the county you are applying to",
        "Tell us how living in the county where you will work helps you",
    ],
)
async def test_a_county_essay_prompt_goes_to_the_model(
    profile: Profile, master: MasterResume, label: str
) -> None:
    saved = with_bank(profile, BankAnswer(patterns=["County"], answer="A County"))
    asked = field(label)
    assert not asks_county(asked)
    reply = DraftAnswer(field_key=asked.key, value="An essay", confidence=0.9, rationale="")
    llm = FakeLLM({"DraftAnswers": [DraftAnswers(answers=[reply])]})
    sheet = await map_answers([asked], saved, master=master, llm=llm)
    assert len(llm.calls_for(DraftAnswers)) == 1
    assert [a.value for a in sheet.answers] == ["An essay"]


@pytest.mark.parametrize(
    "label",
    [
        "Do you live in the county you are applying to?",
        "Reside in the county in which you are applying?",
        "Resident of the county in which the position is located?",
    ],
)
async def test_a_job_county_question_stops_with_a_job_county_reason(
    profile: Profile, master: MasterResume, label: str
) -> None:
    saved = with_bank(profile, BankAnswer(patterns=["County"], answer="A County"))
    llm = FakeLLM()
    sheet = await map_answers([field(label)], saved, master=master, llm=llm)
    assert llm.calls == []
    assert sheet.answers == []
    [missing] = sheet.unanswered
    assert missing.reason == "this asks about the job's county, not where he lives"


@pytest.mark.parametrize(
    "label",
    [
        "Tell us how long you have lived in the county where the position is located",
        "Tell us how many years you have lived in the county where this job is",
    ],
)
async def test_a_tell_us_how_long_job_county_question_stops(
    profile: Profile, master: MasterResume, label: str
) -> None:
    saved = with_bank(profile, BankAnswer(patterns=["County"], answer="A County"))
    llm = FakeLLM()
    sheet = await map_answers([field(label)], saved, master=master, llm=llm)
    assert llm.calls == []
    assert sheet.answers == []
    [missing] = sheet.unanswered
    assert missing.reason == "this asks about the job's county, not where he lives"


def test_questions_that_only_mention_a_county_are_not_the_county_field(
    profile: Profile, master: MasterResume
) -> None:
    onsite = ["Yes, I am local", "Yes, I would relocate", "No"]
    for asks in (
        field("Can you work onsite in Fairview County?", "select", onsite),
        field("Can you work onsite in Fairview County?", "select", ["Yes", "No"]),
        field("State/County"),
        field("County/State"),
        field("State / County"),
        field("Tell us why you want to work for the county and where you live"),
        field("If relocating, why do you want to live in the county?"),
        field("Desired salary for this Fairview County role"),
        field("Willing to relocate to Fairview County?"),
        field("How did you hear about this Fairview County position?"),
        field("Fairview County employee ID (if applicable)"),
    ):
        result = deterministic_answer(asks, profile, master=master)
        assert not (isinstance(result, Unanswered) and "county" in result.reason), result
    salary = field("Desired salary for this Fairview County role")
    assert (
        answer(salary, profile, master).value
        == answer(field("Desired salary"), profile, master).value
    )
    relocate = field("Willing to relocate to Fairview County?")
    assert answer(relocate, profile, master).value == "Yes"
    both = field("Country/County", "combobox", ["United States of America"])
    assert answer(both, profile, master).value == "United States of America"


YEARS_LABEL = "How many years of relevant work experience related to this position do you have?*"
YEARS_OPTIONS = ["0-1 year", "2-3 years", "4+ years"]


def worked(*spans: tuple[str, str]) -> list[Experience]:
    return [
        Experience(
            id=f"job{i}",
            org=f"Org {i}",
            role="Intern",
            start=start,
            end=end,
            bullets=[Fact(id=f"job{i}.1", text="Did a thing")],
        )
        for i, (start, end) in enumerate(spans)
    ]


def terms(*periods: tuple[str, date, date | None]) -> list[WorkPeriod]:
    return [WorkPeriod(entry=entry, start=start, end=end) for entry, start, end in periods]


def years_field(options: list[str] | None = None, kind: FieldKind = "combobox") -> FormField:
    return field(YEARS_LABEL, kind, YEARS_OPTIONS if options is None else options)


def test_years_of_experience_under_a_year_picks_the_range_from_zero(
    profile: Profile, master: MasterResume
) -> None:
    internships = master.model_copy(
        update={"experience": worked(("May 2024", "Aug 2024"), ("May 2025", "Aug 2025"))}
    )
    result = answer(years_field(), profile, internships)
    assert result.value == "0-1 year"
    assert result.source == "resume"
    assert result.exact_name


def test_years_of_experience_counts_overlaps_once(master: MasterResume) -> None:
    overlapping = master.model_copy(
        update={"experience": worked(("May 2024", "Aug 2024"), ("Jul 2024", "Oct 2024"))}
    )
    assert experience_months(overlapping, date(2026, 11, 25)) == 6


def test_years_of_experience_counts_a_current_job_up_to_today(master: MasterResume) -> None:
    current = master.model_copy(update={"experience": worked(("Jun 2026", "Present"))})
    assert experience_months(current, date(2026, 11, 25)) == 6


def test_years_of_experience_stops_when_no_option_covers_the_months(
    profile: Profile, master: MasterResume
) -> None:
    fifteen = master.model_copy(update={"experience": worked(("Jan 2025", "Mar 2026"))})
    result = deterministic_answer(years_field(), profile, master=fifteen)
    assert isinstance(result, Unanswered), result
    assert "months" in result.reason


def test_years_of_experience_counts_work_history_terms_not_the_gap(
    master: MasterResume,
) -> None:
    # The text dates hold a month with no year, which month_of would read as Aug 2025.
    split = master.model_copy(update={"experience": worked(("May - Aug 2025, May", "Sep 2026"))})
    history = terms(
        ("job0", date(2025, 5, 1), date(2025, 8, 1)), ("job0", date(2026, 5, 1), date(2026, 9, 1))
    )
    assert experience_months(split, date(2026, 11, 25), history) == 9


def test_years_of_experience_stops_on_a_date_list_without_work_history(
    profile: Profile, master: MasterResume
) -> None:
    messy = master.model_copy(update={"experience": worked(("May - Aug 2025, May", "Sep 2026"))})
    result = deterministic_answer(years_field(), profile, master=messy)
    assert isinstance(result, Unanswered), result
    assert "May - Aug 2025, May" in result.reason


def test_years_of_experience_counts_a_current_work_history_term_up_to_today(
    master: MasterResume,
) -> None:
    current = master.model_copy(update={"experience": worked(("2026", "Present"))})
    history = terms(("job0", date(2026, 6, 1), None))
    assert experience_months(current, date(2026, 11, 25), history) == 6


def test_years_of_experience_over_a_year_picks_the_covering_range(
    profile: Profile, master: MasterResume
) -> None:
    long = master.model_copy(update={"experience": worked(("Jan 2025", "Feb 2026"))})
    asked = years_field(["Less than 1 year", "1-2 years", "3+ years"])
    assert answer(asked, profile, long).value == "1-2 years"
    assert answer(years_field(["0-1 year", "1+ years"]), profile, long).value == "1+ years"


@pytest.mark.parametrize(
    ("span", "options", "picked"),
    [
        (("Jan 2025", "Dec 2025"), ["0-1 year", "2-3 years"], "0-1 year"),
        (("Jan 2025", "Dec 2025"), ["0-1 year", "1-2 years"], None),
        (("Jan 2024", "Dec 2025"), ["1-2 years", "2-3 years"], None),
        (("Jan 2024", "Dec 2025"), ["1-2 years", "3+ years"], "1-2 years"),
        (("Jan 2025", "Jun 2026"), ["0-2 years", "1-3 years"], None),
        (("Jan 2022", "Dec 2025"), ["2-3 years", "4+ years"], "4+ years"),
        (("Jan 2022", "Nov 2025"), ["2-3 years", "4+ years"], None),
        (("Jan 2022", "Dec 2025"), ["2-3 years", "More than 4 years"], None),
        (("Jan 2022", "Dec 2025"), ["2-3 years", "4 or more years"], "4 or more years"),
        (("Jan 2025", "Feb 2026"), YEARS_OPTIONS, None),
        (("Jan 2025", "Feb 2026"), ["0-6 months", "13-24 months"], "13-24 months"),
        (("Jan 2025", "Sep 2025"), ["0-6 months", "6-12 months"], "6-12 months"),
        (("Jan 2025", "Feb 2026"), ["0-12 months", "13-14 months"], "13-14 months"),
    ],
)
def test_years_of_experience_picks_only_a_single_clearly_covering_option(
    profile: Profile,
    master: MasterResume,
    span: tuple[str, str],
    options: list[str],
    picked: str | None,
) -> None:
    resume = master.model_copy(update={"experience": worked(span)})
    result = deterministic_answer(years_field(options), profile, master=resume)
    if picked is None:
        assert isinstance(result, Unanswered), result
    else:
        assert isinstance(result, Answer), result
        assert result.value == picked


FULL_TIME_PAID_LABELS = [
    "How many years of full-time paid work experience do you have?",
    "Years of paid experience",
]


@pytest.mark.parametrize("label", FULL_TIME_PAID_LABELS)
def test_years_of_experience_full_time_paid_wording_stops_above_zero(
    profile: Profile, master: MasterResume, label: str
) -> None:
    resume = master.model_copy(update={"experience": worked(("Jan 2025", "Feb 2026"))})
    options = ["0-1 year", "1+ years"]
    result = deterministic_answer(field(label, "combobox", options), profile, master=resume)
    assert isinstance(result, Unanswered), result
    assert "full-time or paid" in result.reason
    plain = deterministic_answer(years_field(options), profile, master=resume)
    assert isinstance(plain, Answer), plain
    assert plain.value == "1+ years"


@pytest.mark.parametrize("label", FULL_TIME_PAID_LABELS)
def test_years_of_experience_full_time_paid_wording_answers_from_zero(
    profile: Profile, master: MasterResume, label: str
) -> None:
    resume = master.model_copy(update={"experience": worked(("May 2025", "Aug 2025"))})
    for options, picked in (
        (YEARS_OPTIONS, "0-1 year"),
        (["Less than 1 year", "1-2 years"], "Less than 1 year"),
    ):
        result = deterministic_answer(field(label, "combobox", options), profile, master=resume)
        assert isinstance(result, Answer), result
        assert result.value == picked


def test_years_of_experience_stops_on_an_unreadable_date(
    profile: Profile, master: MasterResume
) -> None:
    vague = master.model_copy(update={"experience": worked(("Summer 2025", "Aug 2025"))})
    result = deterministic_answer(years_field(), profile, master=vague)
    assert isinstance(result, Unanswered), result
    assert "Summer 2025" in result.reason


@pytest.mark.parametrize("kind", ["text", "textarea"])
def test_years_of_experience_types_whole_years_rounded_down_in_a_box(
    profile: Profile, master: MasterResume, kind: FieldKind
) -> None:
    # Oct 2018 to Nov 2026 is 8 years and 2 months: 8, never 9.
    long = master.model_copy(update={"experience": worked(("Oct 2018", "Nov 2026"))})
    result = deterministic_answer(field("Years of Work Experience", kind), profile, master=long)
    assert isinstance(result, Answer), result
    assert result.value == "8"
    assert result.source == "resume"
    nine = master.model_copy(update={"experience": worked(("Jan 2025", "Sep 2025"))})
    short = deterministic_answer(field(YEARS_LABEL), profile, master=nine)
    assert isinstance(short, Answer), short
    assert short.value == "0"


@pytest.mark.parametrize("label", FULL_TIME_PAID_LABELS)
def test_years_of_experience_full_time_paid_wording_stops_in_a_box_above_zero(
    profile: Profile, master: MasterResume, label: str
) -> None:
    resume = master.model_copy(update={"experience": worked(("Jan 2025", "Feb 2026"))})
    result = deterministic_answer(field(label), profile, master=resume)
    assert isinstance(result, Unanswered), result
    assert "full-time, paid or relevant" in result.reason
    summer = master.model_copy(update={"experience": worked(("May 2025", "Aug 2025"))})
    zero = deterministic_answer(field(label), profile, master=summer)
    assert isinstance(zero, Answer), zero
    assert zero.value == "0"


LONG_SPANS = (("Oct 2018", "Nov 2026"),)


@pytest.mark.parametrize(
    "asked",
    [
        field("Years of Work Experience", "combobox"),
        field("Years of Work Experience", "select"),
        field("Years of Work Experience", "date"),
        field("Years of Work Experience", "file"),
        field("Years of Work Experience").model_copy(
            update={"help_text": "Full-time, post-graduation experience only"}
        ),
        field("Years of Work Experience").model_copy(
            update={"help_text": "Please enter in months"}
        ),
        field("How many years of relevant experience do you have for this role?"),
        field("Total years of professional experience in this position"),
        field("Years of experience related to this job"),
        field("How many years of experience do you have for this opportunity?"),
    ],
)
def test_years_of_experience_types_a_count_only_in_a_plain_box(
    profile: Profile, master: MasterResume, asked: FormField
) -> None:
    long = master.model_copy(update={"experience": worked(*LONG_SPANS)})
    result = deterministic_answer(asked, profile, master=long)
    assert isinstance(result, Unanswered), result


def test_years_of_experience_box_keeps_plain_help_text(
    profile: Profile, master: MasterResume
) -> None:
    long = master.model_copy(update={"experience": worked(*LONG_SPANS)})
    asked = field("Years of Work Experience").model_copy(
        update={"help_text": "Total years of professional experience"}
    )
    result = deterministic_answer(asked, profile, master=long)
    assert isinstance(result, Answer), result
    assert result.value == "8"


async def test_a_remembered_answer_beats_the_typed_count(
    profile: Profile, master: MasterResume
) -> None:
    label = "How many years of work experience do you have?"
    long = master.model_copy(update={"experience": worked(*LONG_SPANS)})
    kept = BankAnswer(patterns=[label], answer="7", strict=True)
    banked = profile.model_copy(update={"answer_bank": [*profile.answer_bank, kept]})
    sheet = await map_answers([field(label)], banked, master=long, llm=FakeLLM())
    assert [(a.value, a.source) for a in sheet.answers] == [("7", "answer_bank")]


def test_years_of_experience_box_stops_on_an_unreadable_date_or_a_named_skill(
    profile: Profile, master: MasterResume
) -> None:
    vague = master.model_copy(update={"experience": worked(("Summer 2025", "Aug 2025"))})
    result = deterministic_answer(field(YEARS_LABEL), profile, master=vague)
    assert isinstance(result, Unanswered), result
    long = master.model_copy(update={"experience": worked(("Oct 2018", "Nov 2026"))})
    assert years_answer(field("How many years of experience do you have with SQL?"), long) is None


@pytest.mark.parametrize(
    "asked",
    [
        years_field(["0-6 months", "10-12 months"]),
        years_field(["Less than 1 year", "0-2 years"]),
        years_field(["2-3 years", "4+ years"]),
    ],
)
def test_years_of_experience_stops_on_no_clear_option(
    profile: Profile, master: MasterResume, asked: FormField
) -> None:
    nine = master.model_copy(update={"experience": worked(("Jan 2025", "Sep 2025"))})
    result = deterministic_answer(asked, profile, master=nine)
    assert isinstance(result, Unanswered), result


@pytest.mark.parametrize("option", ["Less than 1 year", "Fewer than 12 months", "0-12 months"])
def test_years_of_experience_picks_less_than_a_year_and_months_ranges(
    profile: Profile, master: MasterResume, option: str
) -> None:
    short = master.model_copy(update={"experience": worked(("May 2025", "Aug 2025"))})
    asked = years_field(["Select One", option, "1-3 years", "3+ years"])
    assert answer(asked, profile, short).value == option


def test_years_of_experience_cuts_a_future_end_date_at_today(master: MasterResume) -> None:
    ahead = master.model_copy(update={"experience": worked(("Sep 2026", "May 2027"))})
    assert experience_months(ahead, date(2026, 11, 25)) == 3


@pytest.mark.parametrize(
    ("spans", "reason"),
    [((), "no experience"), ((("Aug 2025", "May 2025"),), "ends before it starts")],
)
def test_years_of_experience_stops_without_a_usable_history(
    master: MasterResume, spans: tuple[tuple[str, str], ...], reason: str
) -> None:
    odd = master.model_copy(update={"experience": worked(*spans)})
    result = experience_months(odd, date(2026, 11, 25))
    assert isinstance(result, str)
    assert reason in result


def test_years_of_experience_ticks_one_checkbox(profile: Profile, master: MasterResume) -> None:
    short = master.model_copy(update={"experience": worked(("May 2025", "Aug 2025"))})
    assert answer(years_field(kind="checkbox"), profile, short).value == ["0-1 year"]


async def test_years_of_experience_is_answered_without_the_model(
    profile: Profile, master: MasterResume
) -> None:
    short = master.model_copy(update={"experience": worked(("May 2025", "Aug 2025"))})
    llm = FakeLLM()
    sheet = await map_answers([years_field()], profile, master=short, llm=llm)
    assert [(a.value, a.source) for a in sheet.answers] == [("0-1 year", "resume")]
    assert llm.calls == []


@pytest.mark.parametrize(
    ("asked", "spans", "saved"),
    [
        (field(YEARS_LABEL), (("May 2025", "Aug 2025"),), "Less than 1 year"),
        (years_field(["Less than 1 year", "0-2 years"]), (("May 2025", "Aug 2025"),), "0-2 years"),
        (years_field(), (("Summer 2025", "Aug 2025"),), "0-1 year"),
        (years_field(), (("Jan 2025", "Mar 2026"),), "4+ years"),
    ],
)
async def test_a_remembered_answer_fills_a_years_question_the_resume_cant(
    profile: Profile,
    master: MasterResume,
    asked: FormField,
    spans: tuple[tuple[str, str], ...],
    saved: str,
) -> None:
    resume = master.model_copy(update={"experience": worked(*spans)})
    kept = BankAnswer(patterns=[YEARS_LABEL.rstrip("*")], answer=saved, strict=True)
    banked = profile.model_copy(update={"answer_bank": [*profile.answer_bank, kept]})
    llm = FakeLLM()
    sheet = await map_answers([asked], banked, master=resume, llm=llm)
    assert [(a.value, a.source) for a in sheet.answers] == [(saved, "answer_bank")]
    assert llm.calls == []


@pytest.mark.parametrize(
    "asked",
    [
        field("How many years of experience do you have with Python?", "text"),
        field("Do you have at least 2 years of experience?", "radio", YES_NO),
        field("Years of experience in software engineering", "combobox", YEARS_OPTIONS),
    ],
)
def test_years_of_experience_naming_a_skill_is_not_this_question(
    profile: Profile, master: MasterResume, asked: FormField
) -> None:
    assert deterministic_answer(asked, profile, master=master) is None


@pytest.mark.parametrize(
    "label",
    [
        "I am a spouse or partner of someone who serves/served in the U.S. Military",
        "Have you ever been employed by a federal, state or local government entity "
        "(e.g., Military, Civil Service, VA Hospital)?",
    ],
)
def test_a_yes_no_question_about_the_military_isnt_the_veteran_question(
    profile: Profile, master: MasterResume, label: str
) -> None:
    # As CVS asks them; the veteran question's own options say "protected veteran".
    f = field(label, "combobox", ["Yes", "No", "I do not wish to answer"])
    assert deterministic_answer(f, profile, master=master) is None
    veteran = field(
        "Veteran Status", "combobox", ["I am not a protected veteran", "I do not wish to answer"]
    )
    assert answer(veteran, profile, master).value == "I am not a protected veteran"


def test_not_a_veteran_is_never_a_veteran_who_isnt_protected(
    profile: Profile, master: MasterResume
) -> None:
    # CVS's options, in its order.
    f = field(
        "Please select the veteran status which most accurately describes how you identify.",
        "combobox",
        [
            "I identify as one or more of the classifications of protected veterans listed above",
            "I identify as a veteran, just not a protected veteran",
            "I am not a veteran",
            "I do not wish to self-identify",
        ],
    )
    assert profile.eeo.veteran == "not_veteran"
    assert answer(f, profile, master).value == "I am not a veteran"


@pytest.mark.parametrize(("hispanic", "expected"), [("no", "Non-Hispanic"), ("yes", "Hispanic")])
def test_ibms_ethnicity_is_the_hispanic_question(
    profile: Profile, master: MasterResume, hispanic: str, expected: str
) -> None:
    sharing = profile.model_copy(update={"eeo": EEO(hispanic_latino=hispanic, race="white")})  # type: ignore[arg-type]
    f = field("Ethnicity", "radio", ["Hispanic", "Non-Hispanic"])
    assert answer(f, sharing, master).value == expected


@pytest.mark.parametrize(
    ("hispanic", "expected"),
    [("no", "Not Hispanic or Latino"), ("yes", "Hispanic or Latino")],
)
def test_levers_ethnicity_group_with_a_decline_option(
    profile: Profile, master: MasterResume, hispanic: str, expected: str
) -> None:
    sharing = profile.model_copy(update={"eeo": EEO(hispanic_latino=hispanic, race="white")})  # type: ignore[arg-type]
    f = field(
        "Indicate Ethnicity group",
        "radio",
        ["Hispanic or Latino", "Not Hispanic or Latino", "I do not wish to disclose"],
    )
    assert answer(f, sharing, master).value == expected


@pytest.mark.parametrize(
    "options",
    [
        ["Hispanic/Latino", "Not Hispanic/Latino"],
        ["Yes, Hispanic or Latino", "No, not Hispanic or Latino"],
    ],
)
def test_other_wordings_of_the_hispanic_question(
    profile: Profile, master: MasterResume, options: list[str]
) -> None:
    sharing = profile.model_copy(update={"eeo": EEO(hispanic_latino="no", race="white")})  # type: ignore[arg-type]
    assert answer(field("Ethnicity", "radio", options), sharing, master).value == options[1]


HISPANIC_TICK = "I am Hispanic or Latino."


@pytest.mark.parametrize(("hispanic", "expected"), [("yes", HISPANIC_TICK), ("no", [])])
def test_a_lone_hispanic_tick_under_its_question_is_ticked_only_for_yes(
    profile: Profile, master: MasterResume, hispanic: str, expected: str | list[str]
) -> None:
    # Oracle asks "Ethnicity" with this one box, the races in a group of their own.
    sharing = profile.model_copy(update={"eeo": EEO(hispanic_latino=hispanic, race="white")})  # type: ignore[arg-type]
    f = field("Ethnicity", "checkbox", [HISPANIC_TICK])
    assert answer(f, sharing, master).value == expected


@pytest.mark.parametrize("hispanic", ["no", "decline"])
def test_a_lone_hispanic_box_that_is_its_own_label_is_left_as_before(
    profile: Profile, master: MasterResume, hispanic: str
) -> None:
    sharing = profile.model_copy(update={"eeo": EEO(hispanic_latino=hispanic, race="white")})  # type: ignore[arg-type]
    f = field(HISPANIC_TICK, "checkbox", [HISPANIC_TICK])
    assert isinstance(deterministic_answer(f, sharing, master=master), Unanswered)


def test_a_declined_lone_hispanic_tick_is_not_answered(
    profile: Profile, master: MasterResume
) -> None:
    sharing = profile.model_copy(update={"eeo": EEO(hispanic_latino="decline", race="white")})
    f = field("Ethnicity", "checkbox", [HISPANIC_TICK])
    assert isinstance(deterministic_answer(f, sharing, master=master), Unanswered)


def test_a_question_naming_races_is_the_race_question(
    profile: Profile, master: MasterResume
) -> None:
    sharing = profile.model_copy(update={"eeo": EEO(race="asian")})
    races = ["American Indian or Alaska Native", "Asian", "White"]
    f = field("Select the races you identify with.", "checkbox", races)
    assert answer(f, sharing, master).value == ["Asian"]


@pytest.mark.parametrize("label", ["Are you a veteran?", "Are you a protected veteran?"])
def test_ibms_yes_no_veteran_questions(profile: Profile, master: MasterResume, label: str) -> None:
    f = field(label, "radio", ["I do not wish to answer", "No", "Yes"])
    assert profile.eeo.veteran == "not_veteran"
    assert answer(f, profile, master).value == "No"


def test_non_veteran_in_a_veteran_status_list(profile: Profile, master: MasterResume) -> None:
    f = field(
        "Veteran status",
        "combobox",
        ["Armed forces service medal veteran", "Newly separated veteran", "Non-Veteran"],
    )
    assert answer(f, profile, master).value == "Non-Veteran"


@pytest.mark.parametrize(
    "label",
    [
        # Lockheed Martin, on Eightfold.
        "Have you received a Bachelor's degree within the last 24 months or will you graduate "
        "within the next 12 months?",
        "Do you have a degree in Computer Science?",
        "Is your expected graduation date before June 2027?",
    ],
)
def test_a_yes_no_question_about_education_is_not_answered_with_a_name_or_date(
    profile: Profile, master: MasterResume, label: str
) -> None:
    for options in (YES_NO, ["Select One", "Yes", "No"]):
        assert deterministic_answer(field(label, "radio", options), profile, master=master) is None


@pytest.mark.parametrize(
    "label",
    [
        "Will you graduate within the next 12 months?",
        "Are you a current student?",
        "Are you currently enrolled in a university degree program?",
        "Is your expected graduation date before June 2027?",
    ],
)
def test_a_degree_finished_years_ago_does_not_answer_a_student_question(
    experienced_profile: Profile, experienced_master: MasterResume, label: str
) -> None:
    for options in (YES_NO, ["Select One", "Yes", "No"]):
        f = field(label, "radio", options)
        assert deterministic_answer(f, experienced_profile, master=experienced_master) is None


@pytest.mark.parametrize(
    ("label", "kind", "expected"),
    [
        ("What is your expected graduation date?", "text", "May 2016"),
        ("Graduation date", "date", "2016-05-14"),
        ("Graduation year", "text", "2016"),
    ],
)
def test_a_graduation_date_years_ago_is_given_as_it_is(
    experienced_profile: Profile,
    experienced_master: MasterResume,
    label: str,
    kind: FieldKind,
    expected: str,
) -> None:
    f = field(label, kind)
    assert answer(f, experienced_profile, experienced_master).value == expected


_YEARS = ["2024", "2025", "2026", "2027"]


@pytest.mark.parametrize(
    "label",
    [
        # Palantir and Talent Groups, on Lever.
        "Please include your intended graduation year for the degree or relevant learning "
        "program that you are currently pursuing or have completed.",
        "If you are enrolled in a university or college, what year do you graduate?",
        "Graduation year",
    ],
)
@pytest.mark.parametrize("kind", ["select", "combobox", "radio"])
def test_a_list_of_years_gets_the_graduation_year(
    profile: Profile, master: MasterResume, label: str, kind: FieldKind
) -> None:
    assert answer(field(label, kind, _YEARS), profile, master).value == "2026"


def test_a_list_of_dates_gets_the_graduation_month_and_year(
    profile: Profile, master: MasterResume
) -> None:
    label = (
        "If you are currently enrolled in university or a program, what is your expected "
        "graduation date?"
    )
    f = field(label, "select", ["December 2025", "May 2026", "December 2026"])
    assert answer(f, profile, master).value == "May 2026"


@pytest.mark.parametrize(
    "options",
    [
        ["2024", "2025", "2027"],
        ["Spring 2026", "Fall 2026"],
    ],
)
def test_a_graduation_list_without_the_exact_date_never_gets_a_near_one_or_a_name(
    profile: Profile, master: MasterResume, options: list[str]
) -> None:
    for label in (
        "Please include your intended graduation year for the degree you are pursuing.",
        "If you are enrolled in a university or college, what year do you graduate?",
        "What is your expected graduation date?",
    ):
        result = deterministic_answer(field(label, "select", options), profile, master=master)
        assert result is None, (label, result)


@pytest.mark.parametrize(
    ("label", "options", "expected"),
    [
        ("Graduation month and year", ["December 2025", "May 2026"], "May 2026"),
        ("Expected graduation date", _YEARS, "2026"),
    ],
)
def test_a_graduation_list_names_it_either_way(
    profile: Profile, master: MasterResume, label: str, options: list[str], expected: str
) -> None:
    assert answer(field(label, "select", options), profile, master).value == expected


@pytest.mark.parametrize(
    "label",
    [
        "Year of High School Graduation",
        "HS graduation year",
        "Master's graduation year (if applicable)",
        "Graduate school graduation year",
        "MBA graduation date",
        "M.S. graduation date",
        "M.B.A. or Master's graduation date",
        "Master's graduation date (BS/MS program)",
        "If pursuing a Master's after your Bachelor's, expected graduation date",
    ],
)
@pytest.mark.parametrize("kind", ["select", "text"])
def test_another_schools_graduation_is_not_a_bachelors(
    profile: Profile, master: MasterResume, label: str, kind: FieldKind
) -> None:
    f = field(label, kind, _YEARS if kind == "select" else None)
    assert not isinstance(deterministic_answer(f, profile, master=master), Answer)


@pytest.mark.parametrize(
    "case",
    [
        ("Which university are you graduating from?", "text", None, "Northfield State University"),
        (
            "Which university are you graduating from?",
            "select",
            ["Abbott College", "Northfield State University"],
            "Northfield State University",
        ),
        (
            "University of graduation",
            "select",
            ["Abbott College", "Northfield State University"],
            "Northfield State University",
        ),
        (
            "What degree will you receive upon graduation?",
            "select",
            ["Associate's", "B.S. in Computer Science"],
            "B.S. in Computer Science",
        ),
        ("What major are you graduating with?", "text", None, "Computer Science"),
        ("University of graduation", "text", None, "Northfield State University"),
        ("Major upon graduation", "text", None, "Computer Science"),
        ("Graduation University", "text", None, "Northfield State University"),
        ("Graduation College Name", "text", None, "Northfield State University"),
        ("Graduation Degree", "text", None, "B.S. in Computer Science"),
        (
            "If you are a recent graduate, school attended",
            "text",
            None,
            "Northfield State University",
        ),
        (
            "What degree will you receive upon graduation?",
            "text",
            None,
            "B.S. in Computer Science",
        ),
    ],
)
def test_a_school_degree_or_major_question_about_graduating_keeps_its_answer(
    profile: Profile,
    master: MasterResume,
    case: tuple[str, FieldKind, list[str] | None, str],
) -> None:
    label, kind, options, expected = case
    assert answer(field(label, kind, options), profile, master).value == expected


@pytest.mark.parametrize(
    "case",
    [
        ("Expected graduation date (BS/MS/PhD)", "text", None, "May 2026"),
        ("Expected graduation date (BS/MS/PhD)", "select", _YEARS, "2026"),
        ("Bachelor's or Master's graduation year", "select", _YEARS, "2026"),
        ("College graduation", "text", None, "May 2026"),
        ("Graduation (Bachelor's degree)", "text", None, "May 2026"),
        ("Graduation (expected) for your bachelor's degree", "text", None, "May 2026"),
        ("Graduation (MM/YYYY) - most recent degree", "text", None, "May 2026"),
        ("Graduation timeline for your current degree program", "text", None, "May 2026"),
        ("Degree completion/graduation", "text", None, "May 2026"),
        ("Degree conferral / graduation", "text", None, "May 2026"),
        ("Graduation from College (MM/YY)", "text", None, "May 2026"),
        ("Quarter of graduation from university", "text", None, "May 2026"),
    ],
)
def test_a_graduation_that_can_be_a_bachelors_gets_its_date(
    profile: Profile,
    master: MasterResume,
    case: tuple[str, FieldKind, list[str] | None, str],
) -> None:
    label, kind, options, expected = case
    assert answer(field(label, kind, options), profile, master).value == expected


@pytest.mark.parametrize("kind", ["select", "text"])
def test_a_graduate_schools_graduation_never_gets_the_bachelor_university(
    profile: Profile, master: MasterResume, kind: FieldKind
) -> None:
    options = ["Abbott College", "Northfield State University"] if kind == "select" else None
    for label in (
        "Graduate school graduation",
        "School name (graduate program)",
        "University attended for postgraduate studies",
        "Institution of graduate studies",
        "University (graduate school)",
        "Graduate school (if different from undergraduate)",
        "Graduate program university (if not bachelor's)",
        "Graduate School Name (BS/MS)",
        "Undergraduate or Graduate School",
    ):
        f = field(label, kind, options)
        assert deterministic_answer(f, profile, master=master) is None, label


def test_highest_degree_takes_the_or_equivalent_level(
    profile: Profile, master: MasterResume
) -> None:
    capture = CAPTURES / "workday-degree-or-equivalent" / "fields.json"
    options = json.loads(capture.read_text())["fields"][0]["options"]
    level = field("Highest degree completed", "combobox", options)
    assert answer(level, profile, master).value == "Bachelors Degree or Equivalent"


def test_highest_degree_of_a_ba_is_not_a_bs(profile: Profile, master: MasterResume) -> None:
    assert profile.education
    ba = profile.model_copy(
        update={"education": profile.education.model_copy(update={"degree": "B.A. in English"})}
    )
    level = field("Highest degree completed", "combobox", ["BA", "BS"])
    assert answer(level, ba, master).value == "BA"


def test_education_questions_ibm_asks(profile: Profile, master: MasterResume) -> None:
    attended = field(
        "Attended university or higher education degree program?", "radio", ["Yes", "No"]
    )
    assert answer(attended, profile, master).value == "Yes"
    level = field(
        "Degree obtained or currently in progress",
        "combobox",
        ["Associate's Degree/College Diploma", "Bachelor's Degree", "Master's Degree"],
    )
    assert answer(level, profile, master).value == "Bachelor's Degree"
    school = field(
        "Please select the university or higher-education institution where you obtained or "
        "are pursuing your degree",
        "combobox",
    )
    assert answer(school, profile, master).value == profile.education.school  # type: ignore[union-attr]
    assert answer(
        field("Study/Specialization of Degree obtained", "combobox"), profile, master
    ).value == ("Computer Science")


@pytest.mark.parametrize(
    "label",
    [
        "How did you perform in your native language at high school?",
        "How did you perform in mathematics at high school?",
        "What was your secondary school grade average?",
    ],
)
def test_a_high_school_question_is_not_answered_with_the_bachelor_university(
    profile: Profile, master: MasterResume, label: str
) -> None:
    ratings = [
        "Cannot recall",
        "Not a strength",
        "Top 50% at school",
        "Top 20% at school",
        "Top 10% at school",
        "Top 5% at school",
        "Top 1% in the region",
        "Top 0.1% in the region",
        "Top 0.01% in the region",
    ]
    assert deterministic_answer(field(label, "combobox", ratings), profile, master=master) is None
    school = field("School", "select", ["Abbott College", "Northfield State University"])
    assert answer(school, profile, master).value == "Northfield State University"


def test_a_standalone_school_question_takes_his_other_names(
    profile: Profile, master: MasterResume
) -> None:
    named = profile.model_copy(
        update={"school_other_names": {"Northfield State University": ["NSU"]}}
    )
    assert (
        answer(field("School", "select", ["Abbott College", "NSU"]), named, master).value == "NSU"
    )
    typed = answer(field("University", "combobox"), named, master)
    assert typed.value == "Northfield State University"
    assert typed.aliases == ["NSU"]
    assert typed.exact_name is True
    ibm = field(
        "Please select the university or higher-education institution where you obtained or "
        "are pursuing your degree",
        "combobox",
        ["Abbott College", "NSU"],
    )
    assert answer(ibm, named, master).value == "NSU"


@pytest.mark.parametrize(
    "near", ["Northfield State Universty", "Northfield State University Online"]
)
def test_a_standalone_school_question_never_takes_a_near_name(
    profile: Profile, master: MasterResume, near: str
) -> None:
    result = deterministic_answer(
        field("School", "select", [near, "Abbott College"]), profile, master=master
    )
    assert isinstance(result, Unanswered)
    combobox = field("School", "combobox", [near, "Abbott College"])
    assert isinstance(deterministic_answer(combobox, profile, master=master), Unanswered)


@pytest.mark.parametrize(
    ("label", "options"),
    [
        ("What is your current year in school?", ["Freshman", "Junior", "Senior", "Graduate"]),
        ("Which university recruiting event did you attend?", ["Fall Career Fair", "None"]),
        ("Highest level of school completed", ["High School", "Bachelor's", "Master's"]),
    ],
)
def test_a_combobox_that_names_no_school_is_not_given_one(
    profile: Profile, master: MasterResume, label: str, options: list[str]
) -> None:
    result = deterministic_answer(field(label, "combobox", options), profile, master=master)
    assert not (isinstance(result, Answer) and result.value == "Northfield State University")


def test_a_school_question_without_a_resume_takes_the_profiles_other_names(
    profile: Profile,
) -> None:
    named = profile.model_copy(
        update={"school_other_names": {"northfield state university": ["NSU", "nsu"]}}
    )
    picked = deterministic_answer(field("School", "select", ["Abbott College", "NSU"]), named)
    assert isinstance(picked, Answer)
    assert picked.value == "NSU"
    typed = deterministic_answer(field("University", "combobox"), named)
    assert isinstance(typed, Answer)
    assert typed.value == "Northfield State University"
    assert typed.aliases == ["NSU"]


def test_a_school_text_box_keeps_the_profiles_spelling_over_the_resumes(
    profile: Profile, master: MasterResume
) -> None:
    resumed = master.model_copy(
        update={"education": [master.education[0].model_copy(update={"school": "NSU"})]}
    )
    typed = answer(field("School"), profile, resumed)
    assert typed.value == "Northfield State University"
    assert typed.aliases == ["NSU"]


LM_PRIMARY = ["Other", "Job Board/Job Search Site", "Company Website", "Referral", "Social Media"]
LM_DETAILS = ["X", "Other", "Threads", "Instagram", "Facebook", "LinkedIn"]


def job_from(*platforms: str) -> JobContext:
    return JobContext(title="Engineer", company="Acme", description="", platforms=platforms)


def source(f: FormField, job: JobContext | None) -> str | list[str] | FileRef:
    result = source_answer(f, job)
    assert result is not None
    return result.value


@pytest.mark.parametrize(
    ("platforms", "options", "picked"),
    [
        (("linkedin",), LM_PRIMARY, "Social Media"),
        (("handshake",), ["LinkedIn", "Handshake", "Indeed"], "Handshake"),
        (("indeed",), LM_PRIMARY, "Job Board/Job Search Site"),
        (("greenhouse",), LM_PRIMARY, "Company Website"),
        (("icims",), LM_PRIMARY, "Company Website"),
        (("successfactors",), LM_PRIMARY, "Company Website"),
        (("taleo",), LM_PRIMARY, "Company Website"),
        (("oracle",), LM_PRIMARY, "Company Website"),
        # The board it was seen on isn't listed, so LinkedIn, then a well-known site.
        (("indeed",), ["Referral", "LinkedIn", "Other"], "LinkedIn"),
        ((), ["Referral", "Indeed", "Other"], "Indeed"),
    ],
)
def test_how_the_job_was_found_follows_where_teky_saw_it(
    platforms: tuple[str, ...], options: list[str], picked: str
) -> None:
    f = field("How did you hear about this position?", "select", options)
    assert source(f, job_from(*platforms)) == picked


def test_a_company_named_website_is_the_company_site_tier() -> None:
    capture = CAPTURES / "workday-source-company-website" / "fields.json"
    options = next(
        f["options"]
        for f in json.loads(capture.read_text())["fields"]
        if f["key"].endswith("#source--source")
    )
    f = FormField(
        key="#source--source",
        label="How Did You Hear About Us?",
        kind="combobox",
        required=True,
        options=options,
    )
    job = JobContext(
        title="Engineer",
        company="The Aerospace Corporation",
        description="",
        platforms=("workday",),
    )
    assert source(f, job) == "Aerospace Website"


@pytest.mark.parametrize(
    ("company", "platforms", "options", "picked"),
    [
        (
            "TSC",
            ("workday",),
            ["Career Fair", "Career Websites", "Job Sites", "TSC Career Page"],
            "TSC Career Page",
        ),
        (
            "ICF",
            ("workday",),
            ["Employee Referral", "ICF Career Page", "Job Sites"],
            "ICF Career Page",
        ),
        (
            "Clarivate",
            ("workday",),
            ["Event or Professional Association", "Recruitment Team", "Referrals", "Website"],
            "Website",
        ),
        (
            "Markel Group Inc.",
            ("linkedin",),
            ["Select One", "1. Markel Website", "2. LinkedIn", "3. Indeed.com"],
            "2. LinkedIn",
        ),
        ("Acme Robotics Co", ("workday",), ["Referral", "Acme Careers"], "Acme Careers"),
        (
            "International Business Machines",
            ("workday",),
            ["IBM Careers", "Referral"],
            "IBM Careers",
        ),
    ],
)
def test_a_tenants_own_names_for_the_company_site_and_numbered_options_are_read(
    company: str, platforms: tuple[str, ...], options: list[str], picked: str
) -> None:
    f = field("How Did You Hear About Us?", "combobox", options)
    job = JobContext(title="Engineer", company=company, description="", platforms=platforms)
    assert source(f, job) == picked


@pytest.mark.parametrize(
    ("company", "options"),
    [
        ("Acme", ["Boeing Website", "Referral"]),
        ("Acme", ["Acme Hosted Event", "Referral"]),
    ],
)
def test_another_companys_website_or_a_general_one_is_not_taken_as_the_company_site(
    company: str, options: list[str]
) -> None:
    f = field("How Did You Hear About Us?", "combobox", options)
    job = JobContext(title="Engineer", company=company, description="", platforms=("workday",))
    assert source_answer(f, job) is None


AV_SOURCES = [
    "Campus Campaign",
    "Career Websites",
    "Employee Referral",
    "Job Fair",
    "Job Sites",
    "Other",
]


@pytest.mark.parametrize(
    ("company", "options"),
    [
        # AeroVironment's top rows, each opening a list of its own.
        ("AeroVironment", AV_SOURCES),
        # TSC lists its own "TSC Career Page" beside "Career Websites", so that row is not it.
        ("TSC", ["Career Fair", "Career Websites", "Job Sites"]),
    ],
)
@pytest.mark.parametrize("platforms", [("workday",), ("linkedin",), ()])
def test_a_job_sites_row_is_where_linkedin_is_looked_for_never_career_websites(
    company: str, options: list[str], platforms: tuple[str, ...]
) -> None:
    f = field("How Did You Hear About Us?", "combobox", options)
    job = JobContext(title="Engineer", company=company, description="", platforms=platforms)
    result = source_answer(f, job)
    assert result is not None
    assert result.value == "Job Sites"
    assert "company" not in result.rationale


@pytest.mark.parametrize(
    ("kind", "options", "expected"),
    [
        (
            "radio",
            ["Referral", "Company Website", "Job Board", "Social Media", "Other"],
            "Job Board",
        ),
        ("select", ["Referral", "Job Board", "Other"], "Job Board"),
        # A menu can open a second list, so it keeps the rest of the path.
        (
            "combobox",
            ["Job Boards", "Referral"],
            "Job Boards > Internet - Job Boards/Search Engines",
        ),
    ],
)
def test_a_saved_source_path_answers_a_radio_with_its_first_step(
    kind: FieldKind, options: list[str], expected: str
) -> None:
    f = field("How did you hear about us?", kind, options)
    result = source_answer(f, None, "Job Boards > Internet - Job Boards/Search Engines")
    assert result is not None
    assert result.value == expected


MENU_PATH = BankAnswer(
    patterns=["How did you hear about this job?"],
    answer="Job Boards > LinkedIn",
    question="how_found",
)


@pytest.mark.parametrize("kind", ["text", "textarea"])
def test_a_saved_menu_path_types_only_its_last_step_into_a_text_box(kind: FieldKind) -> None:
    f = field("How did you hear about this job?", kind)
    result = bank_answer(f, [MENU_PATH], "Acme")
    assert result is not None
    assert result.value == "LinkedIn"


async def test_a_saved_menu_path_reaches_a_greenhouse_text_box_as_its_last_step(
    profile: Profile,
) -> None:
    f = field("How did you hear about this job?", "text")
    sheet = await map_answers([f], with_bank(profile, MENU_PATH))
    [result] = sheet.answers
    assert (result.value, result.source) == ("LinkedIn", "answer_bank")


@pytest.mark.parametrize(
    ("kind", "options", "expected"),
    [
        ("select", ["Job Boards", "Referral"], "Job Boards"),
        ("radio", ["Job Boards", "Referral"], "Job Boards"),
        ("checkbox", ["Job Boards", "Referral", "Other"], ["Job Boards"]),
        # No first step on the list, so the last one is looked for.
        ("select", ["LinkedIn", "Referral"], "LinkedIn"),
    ],
)
def test_a_saved_menu_path_picks_only_the_option_on_a_fixed_list(
    kind: FieldKind, options: list[str], expected: str | list[str]
) -> None:
    f = field("How did you hear about this job?", kind, options)
    result = bank_answer(f, [MENU_PATH], "Acme")
    assert result is not None
    assert result.value == expected


@pytest.mark.parametrize("options", [["Job Boards", "Referral"], []])
def test_a_saved_menu_path_stays_whole_on_a_menu(options: list[str]) -> None:
    f = field("How did you hear about this job?", "combobox", options)
    result = bank_answer(f, [MENU_PATH], "Acme")
    assert result is not None
    assert result.value == "Job Boards > LinkedIn"


ACME_SOURCES = [
    "Agency or Non-Acme Recruiter",
    "Acme Recruiter",
    "Acme Website",
    "Job Board (Indeed, Glassdoor, etc.)",
    "LinkedIn",
    "Newsletter",
    "Recruiting Event",
    "Referral",
    "X",
    "Other",
]


def test_a_source_checkbox_group_picks_the_company_site() -> None:
    f = field("How did you hear about this job opportunity?", "checkbox", ACME_SOURCES)
    job = JobContext(title="SWE", company="Acme", description="", platforms=("ashby",))
    assert asks_source(f)
    result = source_answer(f, job, "Job Boards > LinkedIn")
    assert result is not None
    assert result.value == ["Acme Website"]


def test_a_lone_checkbox_about_hearing_of_us_is_not_a_source_menu() -> None:
    f = field("How did you hear about us?", "checkbox", ["I agree"])
    assert not asks_source(f)
    assert source_answer(f, None) is None


PATHED = "Job Board > Internet - Job Boards/Search Engines"


@pytest.mark.parametrize(("kind", "expected"), [("radio", "Job Board"), ("combobox", PATHED)])
def test_a_path_already_saved_on_a_form_loses_its_second_step_for_a_fixed_list(
    kind: FieldKind, expected: str
) -> None:
    f = field("How did you hear about us?", kind, ["Referral", "Job Board"])
    assert option_for(f, PATHED) == expected


SOURCE_KEY = "My Information :: #source--source"
HOW_FOUND_JOB_BOARD = BankAnswer(
    patterns=["How did you hear about us?"], answer="Job Board", question="how_found"
)


def covered(pick: str) -> FormField:
    # A Workday draft an earlier run left: its pick sits over the search box, so no options read.
    return FormField(
        key=SOURCE_KEY, label="How Did You Hear About Us?", kind="combobox", current_value=[pick]
    )


def made_before(value: str, source: Source = "default") -> dict[str, tuple[FormField, Answer]]:
    menu = FormField(
        key=SOURCE_KEY, label="How Did You Hear About Us?", kind="combobox", options=AV_SOURCES
    )
    walked = Answer(field_key=SOURCE_KEY, value=value, source=source, confidence=0.95)
    return {SOURCE_KEY: (menu, walked)}


async def covered_result(
    profile: Profile,
    pick: str,
    before: dict[str, tuple[FormField, Answer]],
    *,
    bank: list[BankAnswer] | None = None,
    platforms: tuple[str, ...] = ("linkedin",),
    company: str = "Acme",
) -> Answer | Unanswered:
    banked = profile.model_copy(update={"answer_bank": bank or [HOW_FOUND_JOB_BOARD]})
    job = replace(job_from(*platforms), company=company)
    sheet = await map_answers([covered(pick)], banked, job=job, made_before=before)
    [result] = [*sheet.answers, *sheet.unanswered]
    return result


def saved_source(answer: str) -> list[BankAnswer]:
    return [HOW_FOUND_JOB_BOARD.model_copy(update={"answer": answer})]


@pytest.mark.parametrize(
    ("pick", "value", "saved", "platforms"),
    [
        # The rule picked "Job Sites" and the menu walk went on to its LinkedIn row.
        ("LinkedIn", "Job Sites > LinkedIn", "Job Board", ("linkedin",)),
        # His saved answer named the whole path, and still does.
        ("Indeed", "Job Sites > Indeed", "Job Sites > Indeed", ()),
        ("Other", "Job Sites > Other", "Job Sites > Other", ()),
    ],
)
async def test_a_source_pick_teky_made_on_the_earlier_form_is_kept(
    profile: Profile, pick: str, value: str, saved: str, platforms: tuple[str, ...]
) -> None:
    result = await covered_result(
        profile, pick, made_before(value), bank=saved_source(saved), platforms=platforms
    )
    assert isinstance(result, Answer)
    assert (result.value, result.source) == (value, "default")
    assert f"only {pick} shows over the menu now" in result.rationale


@pytest.mark.parametrize(
    ("pick", "value", "saved", "platforms"),
    [
        # Made from his saved path; the job has since been seen on LinkedIn, whose row the
        # walk would take.
        ("Indeed", "Job Sites > Indeed", "Job Sites > Indeed", ("linkedin",)),
        # Made from his saved path, which now stops at "Job Sites".
        ("Indeed", "Job Sites > Indeed", "Job Sites", ()),
        # The walk reaches Other only where the list holds no board, which the pick hides.
        ("Other", "Job Sites > Other", "Job Board", ("linkedin",)),
    ],
)
async def test_a_step_past_the_rule_s_pick_teky_cant_tell_the_walk_made_is_not_kept(
    profile: Profile, pick: str, value: str, saved: str, platforms: tuple[str, ...]
) -> None:
    result = await covered_result(
        profile, pick, made_before(value), bank=saved_source(saved), platforms=platforms
    )
    assert isinstance(result, Unanswered), result


@pytest.mark.parametrize(
    ("pick", "before"),
    [
        ("LinkedIn", {}),
        ("LinkedIn", made_before("Job Sites > LinkedIn", "human")),
        ("LinkedIn", made_before("Job Sites > LinkedIn", "llm")),
        ("LinkedIn", made_before("Job Sites > Indeed")),
        ("LinkedIn", made_before("Job Fair > LinkedIn")),
        ("Employee Referral", made_before("Job Sites > LinkedIn")),
        ("LinkedIn InMail", made_before("Job Sites > LinkedIn")),
    ],
)
async def test_a_source_pick_teky_cant_vouch_for_is_left_to_check_not_typed_over(
    profile: Profile, pick: str, before: dict[str, tuple[FormField, Answer]]
) -> None:
    result = await covered_result(profile, pick, before)
    assert isinstance(result, Unanswered), result
    assert result.reason == f"{pick} is already chosen on the form; check it"


@pytest.mark.parametrize(
    ("company", "pick", "before"),
    [
        ("Acme Corporation", "acme.org", {}),
        # The earlier fill didn't take, so only the row's first step was written back.
        ("Acme Corporation", "acme.org", made_before("Acme Website")),
        ("Acme", "Corporate Website", {}),
        ("Acme Systems Company", "ASC Career Page", {}),
    ],
)
async def test_a_covered_pick_naming_the_company_s_own_site_is_kept_for_a_job_seen_on_its_ats(
    profile: Profile, company: str, pick: str, before: dict[str, tuple[FormField, Answer]]
) -> None:
    result = await covered_result(
        profile, pick, before, bank=[HOW_FOUND_JOB_BOARD], platforms=("workday",), company=company
    )
    assert isinstance(result, Answer), result
    assert (result.value, result.source) == (pick, "default")


@pytest.mark.parametrize(
    ("pick", "platforms"),
    [
        ("acme.org", ("linkedin",)),
        ("acme.org", ()),
        ("Other Website", ("workday",)),
        ("Job Website", ("workday",)),
        ("Indeed", ("workday",)),
        ("beta.org", ("workday",)),
    ],
)
async def test_a_covered_own_site_pick_stays_to_check_unless_the_job_was_seen_on_its_ats(
    profile: Profile, pick: str, platforms: tuple[str, ...]
) -> None:
    result = await covered_result(
        profile, pick, {}, bank=[HOW_FOUND_JOB_BOARD], platforms=platforms, company="Acme"
    )
    assert isinstance(result, Unanswered), result
    assert result.reason == f"{pick} is already chosen on the form; check it"


async def test_a_source_pick_made_from_answers_since_changed_is_not_kept(
    profile: Profile,
) -> None:
    # Made with no board seen and nothing saved; his saved answer now picks another row.
    result = await covered_result(
        profile,
        "LinkedIn",
        made_before("Job Sites > LinkedIn"),
        bank=saved_source("Job Fair"),
        platforms=(),
    )
    assert isinstance(result, Unanswered), result


def remembered(text: str) -> BankAnswer:
    return BankAnswer(patterns=["How Did You Hear About Us?"], answer=text, strict=True)


async def test_a_strict_remembered_answer_matching_the_pick_keeps_it(profile: Profile) -> None:
    result = await covered_result(profile, "LinkedIn", {}, bank=[remembered("LinkedIn")])
    assert isinstance(result, Answer)
    assert (result.value, result.source) == ("LinkedIn", "answer_bank")


@pytest.mark.parametrize("text", ["Employee Referral", "Job Fair"])
async def test_a_saved_answer_the_earlier_menu_takes_beats_teky_s_pick_but_is_not_typed_over_it(
    profile: Profile, text: str
) -> None:
    for bank in (
        [remembered(text)],
        [BankAnswer(patterns=["How did you hear about us?"], answer=text)],
    ):
        result = await covered_result(
            profile, "LinkedIn", made_before("Job Sites > LinkedIn"), bank=bank
        )
        assert isinstance(result, Unanswered), result


async def test_a_saved_answer_no_row_of_the_earlier_menu_takes_leaves_teky_s_pick(
    profile: Profile,
) -> None:
    careers = BankAnswer(
        patterns=["How did you hear about us?"], answer="Company careers page", kind="choice"
    )
    result = await covered_result(
        profile, "LinkedIn", made_before("Job Sites > LinkedIn"), bank=[careers]
    )
    assert isinstance(result, Answer)
    assert (result.value, result.source) == ("Job Sites > LinkedIn", "default")


def test_a_source_follow_up_labelled_only_details_is_answered_from_its_key() -> None:
    f = FormField(
        key="#Application_Questions_q_customSourceSecondary input[role=combobox]",
        label="Details",
        kind="combobox",
        options=LM_DETAILS,
    )
    assert source(f, job_from("linkedin")) == "LinkedIn"


def test_a_source_question_with_nothing_familiar_is_left_to_the_rest() -> None:
    f = field("How did you hear about us?", "select", ["Friend", "Billboard"])
    assert source_answer(f, job_from("linkedin")) is None


def test_a_major_is_given_the_family_name_a_list_may_use_and_nothing_wider() -> None:
    assert major_aliases("Computer Science") == (
        "Computer and Information Science",
        "Computer and Information Sciences",
    )
    assert major_aliases("computer  science") == major_aliases("Computer Science")
    assert major_aliases("Economics") == ()


def test_a_major_with_its_concentration_is_also_its_field() -> None:
    assert major_names("International Relations — Governance") == ("International Relations",)
    assert major_names("International Relations\u2013Governance") == ("International Relations",)
    assert major_names("International Relations: Governance") == ("International Relations",)
    assert major_names("Computer Science - Machine Learning") == (
        "Computer Science",
        "Computer and Information Science",
        "Computer and Information Sciences",
    )
    assert major_names("Computer Science") == major_aliases("Computer Science")
    # A hyphen inside a word joins it; it doesn't start a concentration.
    assert major_names("Bio-Chemistry") == ()
    # Any value a search box holds may meet major_aliases: it never splits one.
    assert major_aliases("Columbus, OH - Remote") == ()


def test_onsite_question_with_a_relocation_option_gets_that_option(profile: Profile) -> None:
    willing = profile.model_copy(update={"willing_to_relocate": True})
    label = "This position is on-site five days a week. Can you commit?"
    f = field(label, "select", ["Yes", "No", "Open to relocation"])
    result = relocation_option_answer(f, willing)
    assert isinstance(result, Answer)
    assert result.value == "Open to relocation"
    assert result.source == "profile"

    assert relocation_option_answer(field(label, "select", YES_NO), willing) is None
    unwilling = profile.model_copy(update={"willing_to_relocate": False})
    assert relocation_option_answer(f, unwilling) is None
    other = field("What is your favourite colour?", "select", ["Red", "Open to relocation"])
    assert relocation_option_answer(other, willing) is None
    # An option that refuses, adds a need the profile never states, or isn't the only one left.
    nyc = "This role is onsite in NYC five days a week. Can you commit?"
    refusing = ["Yes", "No, I'm not able to relocate", "Open to relocation"]
    result = relocation_option_answer(field(nyc, "select", refusing), willing)
    assert isinstance(result, Answer)
    assert result.value == "Open to relocation"
    for options in (
        ["Yes", "No, I'm not able to relocate"],
        ["Yes, I live locally", "Yes, but I would need relocation assistance", "No"],
        ["Yes", "Willing to relocate", "Open to relocation"],
    ):
        assert relocation_option_answer(field(nyc, "select", options), willing) is None


@pytest.mark.parametrize(
    "label",
    [
        "Are you able to work from our office five days a week?",
        "Are you within commuting distance of our Austin office?",
        "This role is hybrid, three days a week. Does that work for you?",
    ],
)
def test_other_onsite_wordings_get_the_relocation_option(profile: Profile, label: str) -> None:
    willing = profile.model_copy(update={"willing_to_relocate": True})
    f = field(label, "radio", ["Yes", "No", "Open to relocation"])
    result = relocation_option_answer(f, willing)
    assert isinstance(result, Answer)
    assert result.value == "Open to relocation"


def test_a_checkbox_relocation_option_is_ticked(profile: Profile) -> None:
    willing = profile.model_copy(update={"willing_to_relocate": True})
    f = field("Can you work onsite?", "checkbox", ["Yes", "Open to relocation"])
    result = relocation_option_answer(f, willing)
    assert isinstance(result, Answer)
    assert result.value == ["Open to relocation"]


def test_the_relocation_option_steps_aside_for_his_own_onsite_answer(profile: Profile) -> None:
    willing = profile.model_copy(update={"willing_to_relocate": True})
    f = field(
        "This position is on-site five days a week. Can you commit?",
        "select",
        ["Yes", "No", "Open to relocation"],
    )
    asks = willing.model_copy(update={"ask_each_time": ["onsite"]})
    assert relocation_option_answer(f, asks) is None
    saved = BankAnswer(patterns=["Can you work onsite?"], answer="Yes", question="onsite")
    banked = willing.model_copy(update={"answer_bank": [*willing.answer_bank, saved]})
    assert relocation_option_answer(f, banked) is None


@pytest.mark.parametrize(
    "negated",
    [
        "No, I don't want to relocate",
        "Relocation isn't possible for me",
        "I would never relocate",
        "I decline to relocate",
        "I prefer to stay where I am rather than relocate",
        "I wouldn't relocate",
        "I prefer not to relocate",
        "I couldn't relocate",
        "I haven't considered relocating",
        "Yes, I'm local and can commute without relocating",
    ],
)
def test_a_negated_relocation_option_is_never_picked(profile: Profile, negated: str) -> None:
    willing = profile.model_copy(update={"willing_to_relocate": True})
    nyc = "This role is onsite in NYC five days a week. Can you commit?"
    assert relocation_option_answer(field(nyc, "select", ["Yes", negated]), willing) is None
    both = ["Yes", negated, "Open to relocation"]
    result = relocation_option_answer(field(nyc, "select", both), willing)
    assert isinstance(result, Answer)
    assert result.value == "Open to relocation"


def test_the_relocation_option_steps_aside_when_the_office_is_in_his_city(
    profile: Profile,
) -> None:
    willing = profile.model_copy(update={"willing_to_relocate": True})
    label = f"This role is onsite at our {profile.address.city} office five days a week. Commit?"
    f = field(label, "select", ["Yes", "No", "Open to relocation"])
    assert relocation_option_answer(f, willing) is None


@pytest.mark.parametrize(
    ("parent", "choices", "picked"),
    [
        ("Acme Career Page", ["Acme Career Page"], "Acme Career Page"),
        ("2. Acme Website", ["Acme Talent Network", "Acme Website"], "Acme Website"),
        (
            "Website",
            ["Beyond", "Other Website", "Corporate Website", "LinkedIn"],
            "Corporate Website",
        ),
        ("Acme Robotics Website", ["acmerobotics.com", "Acme Talent Network"], "acmerobotics.com"),
        ("Acme Website", ["Acme Talent Network", "Acme.com"], "Acme.com"),
        ("Careers Page", ["Careers at Acme"], "Careers at Acme"),
        # Nothing here names the same site.
        ("Acme Website", ["Acme Talent Network", "LinkedIn"], None),
        ("Website", ["Other Website", "LinkedIn"], None),
        ("Website", ["indeed.com", "Beyond"], None),
        ("Acme Website", ["indeed.com", "Acme Talent Network"], None),
        ("Job Boards", ["Corporate Website", "LinkedIn"], None),
        ("Job Boards", ["Indeed"], None),
        ("Social Media", ["Website"], None),
        ("Career Websites", ["Corporate Website", "Career Websites"], None),
        ("Other Website", ["Other Website"], None),
    ],
)
def test_an_own_site_row_that_opens_a_list_is_followed_to_the_row_naming_the_same_site(
    parent: str, choices: list[str], picked: str | None
) -> None:
    assert own_site_choice(parent, choices) == picked


WHERE_YOU_LIVE = [
    "Please provide the county you live in",
    "The county in which you reside",
    "Please list the county where you reside",
]


@pytest.mark.parametrize("label", WHERE_YOU_LIVE)
async def test_a_where_you_live_county_wording_takes_the_county_rule(
    profile: Profile, master: MasterResume, label: str
) -> None:
    llm = FakeLLM()
    sheet = await map_answers([field(label)], profile, master=master, llm=llm)
    assert llm.calls == []
    assert sheet.answers == []
    [missing] = sheet.unanswered
    assert missing.reason == "the profile has no county"
    saved = with_bank(profile, BankAnswer(patterns=["County"], answer="A County"))
    sheet = await map_answers([field(label)], saved, master=master, llm=llm)
    assert llm.calls == []
    assert [(a.value, a.source) for a in sheet.answers] == [("A County", "answer_bank")]
    preferred = with_bank(profile, BankAnswer(patterns=["Preferred county"], answer="B County"))
    sheet = await map_answers([field(label)], preferred, master=master, llm=llm)
    assert llm.calls == []
    assert sheet.answers == []


@pytest.mark.parametrize(
    ("options", "days", "expected"),
    [
        (["Immediately", "2 weeks", "30 days", "More than 30 days"], 170, "More than 30 days"),
        (["Less than 1 month", "1-3 months", "3+ months"], 170, "3+ months"),
        (["Immediately", "Two weeks", "One month", "One month +"], 170, "One month +"),
        (["Less than 1 month", "1-3 months", "3+ months"], 100, None),
        (["Less than 1 month", "1-3 months", "3+ months"], -5, None),
        (["Immediately", "2 weeks", "Upon graduation", "3+ months"], 170, None),
        (["Immediately", "2 weeks", "1 month"], 170, None),
    ],
)
def test_start_date_duration_options(
    profile: Profile, master: MasterResume, options: list[str], days: int, expected: str | None
) -> None:
    dated = profile.model_copy(update={"earliest_start": date.today() + timedelta(days=days)})
    f = field("When can you start?", "radio", options)
    result = deterministic_answer(f, dated, master=master)
    if expected is None:
        assert not isinstance(result, Answer)
    else:
        assert isinstance(result, Answer)
        assert (result.value, result.source) == (expected, "profile")


HYBRID_LABEL = (
    "This role is tied to the office location listed in the job posting. Team members are "
    "expected to work from the office 3 days per week as part of Acme's hybrid work model. "
    "Are you currently based in the listed location and able to work in person 3 days per week?"
)


def onsite_yes(profile: Profile) -> Profile:
    saved = BankAnswer(
        patterns=list(BY_ID["onsite"].patterns), answer="Yes", kind="choice", question="onsite"
    )
    return with_bank(profile, saved)


def based_in_job(location: str | None) -> JobContext:
    return JobContext(title="Engineer", company="Acme", description="", location=location)


@pytest.mark.parametrize(
    ("location", "expected"),
    [
        ("Columbus, OH", "Yes"),
        ("San Francisco, CA", "No"),
        ("San Francisco", "No"),
        ("Cleveland, Texas", "No"),
        ("London, United Kingdom", "No"),
        ("New York", "No"),
    ],
)
async def test_based_in_job_location_answers_from_a_specific_city(
    profile: Profile, master: MasterResume, location: str, expected: str
) -> None:
    llm = FakeLLM()
    f = field(HYBRID_LABEL, "radio", YES_NO)
    sheet = await map_answers(
        [f], onsite_yes(profile), master=master, job=based_in_job(location), llm=llm
    )
    assert llm.calls == []
    [answer] = sheet.answers
    assert (answer.value, answer.source) == (expected, "profile")
    assert location in answer.rationale


@pytest.mark.parametrize(
    ("location", "ask_each_time", "saved_onsite"),
    [
        (None, False, True),
        ("Remote", False, True),
        ("Remote - Columbus, OH", False, True),
        ("United States", False, True),
        ("Ohio", False, True),
        ("San Francisco, CA; New York, NY", False, True),
        ("San Francisco, CA, New York, NY", False, True),
        ("Columbus, OH", False, False),
        ("Columbus, OH", True, True),
    ],
)
async def test_based_in_job_location_keeps_asking_for_coarse_locations(
    profile: Profile,
    master: MasterResume,
    location: str | None,
    ask_each_time: bool,
    saved_onsite: bool,
) -> None:
    asked = onsite_yes(profile) if saved_onsite else profile
    if ask_each_time:
        asked = asked.model_copy(update={"ask_each_time": ["onsite"]})
    llm = FakeLLM()
    f = field(HYBRID_LABEL, "radio", YES_NO)
    sheet = await map_answers([f], asked, master=master, job=based_in_job(location), llm=llm)
    assert sheet.answers == []
    assert llm.calls == []
    [missing] = sheet.unanswered
    assert missing.reason != "no rule or saved answer fits"


async def test_based_in_job_location_leaves_relocation_alternatives(
    profile: Profile, master: MasterResume
) -> None:
    llm = FakeLLM()
    f = field("Are you based in or willing to relocate to the listed location?", "radio", YES_NO)
    sheet = await map_answers(
        [f], profile, master=master, job=based_in_job("San Francisco, CA"), llm=llm
    )
    assert all(a.value != "No" for a in sheet.answers)


@pytest.mark.parametrize(
    "location",
    [
        None,
        "",
        "Remote",
        "United States",
        "Ohio",
        "New York",
        "EMEA",
        "San Francisco, CA; New York, NY",
        "San Francisco, CA | Austin, TX",
        "San Francisco, CA, New York, NY",
        "San Francisco, CA or New York, NY",
        "Remote - Columbus, OH",
    ],
)
def test_one_city_rejects_office_lists(location: str | None) -> None:
    assert one_city(location) is None


@pytest.mark.parametrize(
    ("location", "expected"),
    [
        ("Columbus, OH", ("columbus", "ohio", "us")),
        ("Columbus", ("columbus", None, None)),
        ("San Francisco", ("san francisco", "california", "us")),
        ("SF", ("san francisco", "california", "us")),
        ("London", ("london", None, None)),
        ("Cleveland, Texas", ("cleveland", "texas", "us")),
        ("London, United Kingdom", ("london", None, "united kingdom")),
    ],
)
def test_one_city_reads_a_single_place(
    location: str, expected: tuple[str, str | None, str | None]
) -> None:
    assert one_city(location) == expected


@pytest.mark.parametrize(
    ("location", "expected"),
    [
        ("New York", ("new york", "new york", "us")),
        ("new york", ("new york", "new york", "us")),
        ("New York, NY", ("new york", "new york", "us")),
        ("Columbus, OH", ("columbus", "ohio", "us")),
        ("Washington", None),
        ("New York, USA", None),
        ("San Francisco, CA; New York, NY", None),
        (None, None),
    ],
)
def test_office_town_reads_bare_new_york_as_the_city(
    location: str | None, expected: tuple[str, str | None, str | None] | None
) -> None:
    assert office_town(location) == expected


def with_city(profile: Profile, city: str, state: str) -> Profile:
    return profile.model_copy(
        update={"address": profile.address.model_copy(update={"city": city, "state": state})}
    )


@pytest.mark.parametrize(
    "location",
    ["Columbus", "Dublin", "Portland", "London", "Paris", "Dublin, OH", "Cleveland, OH"],
)
async def test_based_in_job_location_needs_the_jobs_state_to_match(
    profile: Profile, master: MasterResume, location: str
) -> None:
    llm = FakeLLM()
    f = field(HYBRID_LABEL, "radio", YES_NO)
    sheet = await map_answers(
        [f], onsite_yes(profile), master=master, job=based_in_job(location), llm=llm
    )
    assert sheet.answers == []
    assert llm.calls == []
    [missing] = sheet.unanswered
    assert missing.reason != "no rule or saved answer fits"


@pytest.mark.parametrize(
    "label",
    [
        "Are you located in the United States? This is required for the location of this role.",
        "Do you currently reside in the US? The job location is listed above.",
    ],
)
def test_based_in_job_location_needs_the_place_as_object(profile: Profile, label: str) -> None:
    f = field(label, "radio", YES_NO)
    assert based_in_job_location_answer(f, profile, based_in_job("San Francisco, CA")) is None
    f = field(HYBRID_LABEL, "radio", YES_NO)
    assert isinstance(
        based_in_job_location_answer(f, onsite_yes(profile), based_in_job("San Francisco, CA")),
        Answer,
    )


@pytest.mark.parametrize(
    ("home", "location", "expected"),
    [
        (("Jersey City", "NJ"), "New York, NY", None),
        (("Arlington", "VA"), "Washington, DC", None),
        (("Columbus", "OH"), "Pittsburgh, PA", None),
        (("Columbus", "OH"), "Toronto, Canada", None),
        (("Columbus", "OH"), "Columbus, GA", "No"),
        (("Columbus", "OH"), "Austin, TX", "No"),
        (("Columbus", "OH"), "San Francisco", "No"),
        (("Columbus", "OH"), "London, United Kingdom", "No"),
        (("Columbus", "OH"), "Columbus, OH", "Yes"),
    ],
)
async def test_based_in_job_location_keeps_asking_across_a_state_line(
    profile: Profile,
    master: MasterResume,
    home: tuple[str, str],
    location: str,
    expected: str | None,
) -> None:
    llm = FakeLLM()
    f = field(HYBRID_LABEL, "radio", YES_NO)
    lives = onsite_yes(with_city(profile, *home))
    sheet = await map_answers([f], lives, master=master, job=based_in_job(location), llm=llm)
    assert llm.calls == []
    if expected is None:
        assert sheet.answers == []
        [missing] = sheet.unanswered
        assert missing.reason != "no rule or saved answer fits"
    else:
        [answer] = sheet.answers
        assert answer.value == expected


@pytest.mark.parametrize(
    ("a", "b", "expected"),
    [
        ("ohio", "pennsylvania", True),
        ("pennsylvania", "ohio", True),
        ("new jersey", "new york", True),
        ("virginia", "district of columbia", True),
        ("ohio", "georgia", False),
        ("alaska", "washington", False),
    ],
)
def test_states_border(a: str, b: str, expected: bool) -> None:
    assert states_border(a, b) is expected


async def test_based_in_job_location_keeps_asking_when_another_office_is_listed(
    profile: Profile, master: MasterResume
) -> None:
    # Ashby's primary office plus a secondary one, as the job's location carries them.
    llm = FakeLLM()
    f = field(HYBRID_LABEL, "radio", YES_NO)
    lives = onsite_yes(with_city(profile, "New York", "NY"))
    job = based_in_job("San Francisco; New York")
    sheet = await map_answers([f], lives, master=master, job=job, llm=llm)
    assert sheet.answers == []
    assert llm.calls == []
    [missing] = sheet.unanswered
    assert missing.reason != "no rule or saved answer fits"


@pytest.mark.parametrize(
    ("label", "location"),
    [
        ("Are you currently residing in the location you provided above?", "Austin, TX"),
        ("Are you currently located in the location listed on your resume?", "Austin, TX"),
        ("Are you currently located in the location you selected above?", "Austin, TX"),
        ("Are you located in the location in your application?", "Austin, TX"),
        ("Are you located in the office location's time zone?", "Atlanta, GA"),
        ("Are you located in the job location time zone?", "Atlanta, GA"),
        ("Are you based in the location?", "Austin, TX"),
    ],
)
def test_based_in_job_location_leaves_his_own_place_and_time_zones(
    profile: Profile, label: str, location: str
) -> None:
    f = field(label, "radio", YES_NO)
    assert based_in_job_location_answer(f, onsite_yes(profile), based_in_job(location)) is None


@pytest.mark.parametrize(
    "label",
    [
        "Are you based in the location of this role?",
        "Are you located in the location in the job posting?",
        "Are you living in this location?",
        "Are you based in the office location?",
    ],
)
def test_based_in_job_location_reads_the_jobs_place(profile: Profile, label: str) -> None:
    f = field(label, "radio", YES_NO)
    answer = based_in_job_location_answer(f, profile, based_in_job("Austin, TX"))
    assert isinstance(answer, Answer)
    assert answer.value == "No"


@pytest.mark.parametrize(
    ("location", "expected"),
    [("Columbus, OH", None), ("Austin, TX", "No")],
)
@pytest.mark.parametrize(
    "rest",
    [
        "authorized to work in the US without sponsorship",
        "able to start within two weeks",
        "have a valid driver's license",
    ],
)
def test_based_in_job_location_checks_only_the_place_of_a_joined_question(
    profile: Profile, location: str, expected: str | None, rest: str
) -> None:
    f = field(f"Are you based in the listed location and {rest}?", "radio", YES_NO)
    result = based_in_job_location_answer(f, onsite_yes(profile), based_in_job(location))
    if expected is None:
        assert isinstance(result, Unanswered)
    else:
        assert isinstance(result, Answer)
        assert result.value == expected


HERE = "Yes, I\u2019m based in this location and able to work from the office 3 days per week"
RELOCATE = "No, I\u2019m not based in this location but willing to relocate"
REMOTE_ONLY = "No, I\u2019m only able to work remotely"
OTHER = "Other (optional context)"
HARVEY_LABEL = (
    "This role is tied to the office location listed in the job posting. Team members are "
    "expected to work from the office 3 days per week as part of Harvey\u2019s hybrid work model. "
    "Are you currently based in the listed location and able to work in person 3 days per week?"
)
HARVEY_OPTIONS = [HERE, RELOCATE, REMOTE_ONLY, OTHER]


async def test_based_in_job_location_picks_relocate_line_from_sentence_choices(
    profile: Profile, master: MasterResume
) -> None:
    llm = FakeLLM()
    f = field(HARVEY_LABEL, "radio", HARVEY_OPTIONS)
    sheet = await map_answers(
        [f], onsite_yes(profile), master=master, job=based_in_job("New York"), llm=llm
    )
    assert llm.calls == []
    [answer] = sheet.answers
    assert (answer.value, answer.source) == (RELOCATE, "profile")
    assert "willing_to_relocate" in answer.rationale


class Seat(NamedTuple):
    city: str
    state: str
    onsite: bool
    relocates: bool
    location: str
    options: list[str]
    expected: str | None
    # Part of the stop reason, so a stop for the wrong reason fails.
    reason: str = ""
    label: str = HARVEY_LABEL


NEEDS_HELP = "No, I\u2019m not based here but I would need relocation assistance"
AND_MORE = "Yes, I\u2019m based here and authorized to work without sponsorship"
NOT_ONLY = "its choices aren't"
NOT_OURS = "none of its choices"


@pytest.mark.parametrize(
    "seat",
    [
        Seat("New York", "NY", True, True, "New York", HARVEY_OPTIONS, HERE),
        Seat("New York", "NY", False, True, "New York", HARVEY_OPTIONS, None, "in the office"),
        Seat("Columbus", "OH", True, False, "Austin, TX", HARVEY_OPTIONS, None, "relocate"),
        Seat("Jersey City", "NJ", True, True, "New York", HARVEY_OPTIONS, None, "may or may not"),
        Seat(
            "Columbus", "OH", True, True, "Austin, TX", [HERE, REMOTE_ONLY, OTHER], None, NOT_OURS
        ),
        Seat(
            "Columbus",
            "OH",
            True,
            True,
            "Austin, TX",
            [HERE, "Yes, in the office", OTHER],
            None,
            NOT_ONLY,
        ),
        Seat("Columbus", "OH", True, True, "Columbus, OH", [HERE, RELOCATE, REMOTE_ONLY], HERE),
        Seat("Columbus", "OH", True, True, "Austin, TX", [HERE, RELOCATE, REMOTE_ONLY], RELOCATE),
        Seat("Columbus", "OH", True, True, "Austin, TX", [HERE, NEEDS_HELP, OTHER], None, NOT_OURS),
        Seat("Columbus", "OH", True, True, "Columbus, OH", [AND_MORE, RELOCATE], None, NOT_OURS),
        Seat("Columbus", "OH", True, True, "Austin, TX", [REMOTE_ONLY, OTHER], None, NOT_ONLY),
        # A "but", a limit or an extra claim after the Yes says more than that he's based there.
        Seat(
            "Columbus",
            "OH",
            True,
            True,
            "Columbus, OH",
            [
                "Yes, I\u2019m based in this location but unable to work from the office 3 days "
                "per week",
                RELOCATE,
                REMOTE_ONLY,
            ],
            None,
            NOT_OURS,
        ),
        Seat(
            "Columbus",
            "OH",
            True,
            True,
            "Columbus, OH",
            ["Yes, but only 1-2 days per week", "No"],
            None,
            NOT_ONLY,
        ),
        Seat(
            "Columbus",
            "OH",
            True,
            True,
            "Columbus, OH",
            ["Yes, I\u2019m based here; I will need visa sponsorship", "No"],
            None,
            NOT_ONLY,
        ),
        Seat(
            "Columbus",
            "OH",
            True,
            False,
            "Columbus, OH",
            ["Yes, I\u2019m willing to relocate", "No"],
            None,
            NOT_ONLY,
        ),
        # Whatever comes before the "but" is a claim too.
        Seat(
            "Columbus",
            "OH",
            True,
            True,
            "Austin, TX",
            ["Yes", "No, I live outside the US but am willing to relocate", "Other"],
            None,
            NOT_OURS,
            "Are you based in the listed location?",
        ),
        Seat("Columbus", "OH", True, False, "Austin, TX", ["Yes", "No", "Other"], None, NOT_OURS),
    ],
)
def test_based_in_job_location_sentence_choices_stop_or_say_here(
    profile: Profile, seat: Seat
) -> None:
    lives = with_city(profile, seat.city, seat.state).model_copy(
        update={"willing_to_relocate": seat.relocates}
    )
    if seat.onsite:
        lives = onsite_yes(lives)
    f = field(seat.label, "radio", seat.options)
    result = based_in_job_location_answer(f, lives, based_in_job(seat.location))
    if seat.expected is None:
        assert isinstance(result, Unanswered)
        assert seat.reason in result.reason
    else:
        assert isinstance(result, Answer)
        assert result.value == seat.expected


def test_based_in_job_location_wont_offer_a_move_for_an_office_he_said_no_to(
    profile: Profile,
) -> None:
    saved = BankAnswer(
        patterns=list(BY_ID["onsite"].patterns), answer="No", kind="choice", question="onsite"
    )
    lives = with_bank(with_city(profile, "Austin", "TX"), saved)
    f = field(HARVEY_LABEL, "radio", HARVEY_OPTIONS)
    result = based_in_job_location_answer(f, lives, based_in_job("New York"))
    assert isinstance(result, Unanswered)
    assert "office" in result.reason


def test_based_in_job_location_wont_pick_a_relocate_line_that_claims_more(
    profile: Profile,
) -> None:
    saved = BankAnswer(
        patterns=list(BY_ID["onsite"].patterns), answer="No", kind="choice", question="onsite"
    )
    lives = with_bank(with_city(profile, "Austin", "TX"), saved).model_copy(
        update={"willing_to_relocate": True}
    )
    options = [
        "Yes",
        "No, I\u2019m not based here but willing to relocate and require visa sponsorship",
        "Other",
    ]
    f = field("Are you based in the listed location?", "radio", options)
    result = based_in_job_location_answer(f, lives, based_in_job("New York"))
    assert isinstance(result, Unanswered)
    assert NOT_OURS in result.reason


def test_based_in_job_location_wont_pick_an_away_line_that_says_he_is_here(
    profile: Profile,
) -> None:
    lives = onsite_yes(with_city(profile, "Columbus", "OH")).model_copy(
        update={"willing_to_relocate": True}
    )
    options = [HERE, "No, I am in the area but willing to relocate", REMOTE_ONLY]
    f = field(HARVEY_LABEL, "radio", options)
    result = based_in_job_location_answer(f, lives, based_in_job("Austin, TX"))
    assert isinstance(result, Unanswered)
    assert NOT_OURS in result.reason


def test_based_in_job_location_picks_an_away_line_that_says_he_no_longer_lives_here(
    profile: Profile,
) -> None:
    lives = onsite_yes(with_city(profile, "Columbus", "OH")).model_copy(
        update={"willing_to_relocate": True}
    )
    away = "No, I\u2019m no longer based here but willing to relocate"
    f = field(HARVEY_LABEL, "radio", [HERE, away, REMOTE_ONLY])
    result = based_in_job_location_answer(f, lives, based_in_job("Austin, TX"))
    assert isinstance(result, Answer)
    assert result.value == away


@pytest.mark.parametrize(
    "here",
    [
        "Yes, I\u2019m based here and a US citizen able to work in the office",
        "Yes, I\u2019m based here and need accommodations in the office",
        "Yes, I\u2019m based here and require sponsorship",
    ],
)
def test_based_in_job_location_wont_pick_a_here_line_that_claims_more(
    profile: Profile, here: str
) -> None:
    lives = onsite_yes(with_city(profile, "Columbus", "OH")).model_copy(
        update={"willing_to_relocate": True}
    )
    f = field(HARVEY_LABEL, "radio", [here, RELOCATE])
    result = based_in_job_location_answer(f, lives, based_in_job("Columbus, OH"))
    assert isinstance(result, Unanswered)
    assert NOT_OURS in result.reason


@pytest.mark.parametrize(
    ("location", "expected"),
    [("Columbus, OH", "Yes"), ("Austin, TX", "No, but open to relocating")],
)
def test_based_in_job_location_reads_a_plain_yes_with_a_relocating_no(
    profile: Profile, location: str, expected: str
) -> None:
    f = field(HYBRID_LABEL, "radio", ["Yes", "No", "No, but open to relocating"])
    result = based_in_job_location_answer(f, onsite_yes(profile), based_in_job(location))
    assert isinstance(result, Answer)
    assert result.value == expected


def test_based_in_job_location_says_why_it_left_a_text_field(profile: Profile) -> None:
    f = field(HYBRID_LABEL, "text", None)
    result = based_in_job_location_answer(f, onsite_yes(profile), based_in_job("Columbus, OH"))
    assert isinstance(result, Unanswered)
    assert "too broad" not in result.reason


def test_travel_stance_only_from_stated_preference(profile: Profile) -> None:
    for label in (
        "Are you open to travel?",
        "Are you willing to travel?",
        "Are you comfortable traveling for work?",
    ):
        f = field(label, "radio", YES_NO)
        for stated, value in ((True, "Yes"), (False, "No")):
            result = deterministic_answer(f, profile, travel_ok=stated)
            assert isinstance(result, Answer)
            assert result.value == value
        # No stated stance is a stop, not a question for the saved answers or the model.
        unset = deterministic_answer(f, profile)
        assert isinstance(unset, Unanswered)
        assert "Settings" in unset.reason
        assert travel_answer(f, None) == unset
    for label in (
        "Are you willing to travel up to 50%?",
        "Are you able to travel to our Austin office 3 days a week?",
        "Does this role require travel?",
        "How often are you willing to travel?",
    ):
        f = field(label, "radio", YES_NO)
        assert deterministic_answer(f, profile, travel_ok=True) is None
        assert deterministic_answer(f, profile) is None
    # Relocating and commuting are other questions, answered by their own rules.
    for label in ("Are you willing to relocate?", "Are you able to commute to our office?"):
        assert travel_answer(field(label, "radio", YES_NO), True) is None
    # Saying he has a reason not to travel, or a license, or that he'd relocate, is not his
    # travel stance; the relocate question keeps its own rule.
    for label in (
        "Is there any reason you would not be able to travel?",
        "Do you have any restrictions that would prevent you from being able to travel?",
        "Are you able to travel, and do you have a valid driver's license?",
        "Are you willing to travel internationally?",
        "This role requires extensive travel. Are you willing to travel?",
    ):
        f = field(label, "radio", YES_NO)
        for stated in (True, False):
            assert travel_answer(f, stated) is None, (label, stated)
    both = field("Are you willing to travel and relocate for this role?", "radio", YES_NO)
    relocate = deterministic_answer(both, profile.model_copy(update={"willing_to_relocate": False}))
    assert isinstance(relocate, Answer)
    assert relocate.value == "No"
    # Up to 75% travel is more than a plain yes, wherever the form says it.
    amount = field("Are you open to travel?", "radio", YES_NO).model_copy(
        update={"help_text": "This role requires up to 75% travel."}
    )
    assert travel_answer(amount, True) is None
    # Workday and other selects carry a placeholder beside Yes and No.
    for options in (["Select One", "Yes", "No"], ["Please select", "Yes", "No"], ["", "Yes", "No"]):
        f = field("Are you open to travel?", "select", options)
        result = deterministic_answer(f, profile, travel_ok=True)
        assert isinstance(result, Answer), options
        assert result.value == "Yes"
        assert isinstance(deterministic_answer(f, profile), Unanswered)
    # A plain travel question the setting can't pick an option for still stops.
    odd = field("Are you open to travel?", "radio", ["Sometimes", "Never"])
    assert isinstance(deterministic_answer(odd, profile, travel_ok=True), Unanswered)
    assert isinstance(deterministic_answer(field("Are you open to travel?"), profile), Unanswered)


NORTHWIND = JobContext(title="Engineer", company="Northwind", description="")


def lone_box(label: str, help_text: str | None = None) -> FormField:
    return FormField(
        key="#terms",
        label=label,
        kind="checkbox",
        options=[label],
        required=True,
        help_text=help_text,
    )


@pytest.mark.parametrize(
    "f",
    [
        lone_box(
            "I willingly accept the Terms and Conditions for submitting an application with "
            "Northwind*"
        ),
        lone_box("Please review and acknowledge Northwind's Applicant Privacy Notice"),
        field("Do you agree to the Terms of Use?", "radio", YES_NO),
        lone_box("You agree to the terms and conditions"),
        lone_box(
            "I accept the terms and conditions",
            help_text="By checking this box, you agree to the Terms and Conditions and Privacy "
            "Policy.",
        ),
        lone_box(
            "I accept the terms and conditions",
            help_text="Northwind must keep this data private.",
        ),
        lone_box(
            "I accept the terms and conditions",
            help_text="Northwind will have access to the information submitted.",
        ),
    ],
)
async def test_terms_box_is_ticked(profile: Profile, master: MasterResume, f: FormField) -> None:
    llm = FakeLLM()
    sheet = await map_answers(
        [f], profile, master=master, llm=llm, job=NORTHWIND, tick_terms_boxes=True
    )
    assert sheet.unanswered == []
    [result] = sheet.answers
    assert llm.calls == []
    assert result.source == "default"
    assert result.value == ([f.options[0]] if f.kind == "checkbox" else "Yes")


@pytest.mark.parametrize(
    "f",
    [
        lone_box(
            "I willingly accept the Terms and Conditions for submitting an application with "
            "Northwind*"
        ),
        field("Do you agree to the Terms of Use?", "radio", YES_NO),
    ],
    ids=["lone_box", "radio"],
)
async def test_terms_box_stops_when_switch_off(
    profile: Profile, master: MasterResume, f: FormField
) -> None:
    reply = DraftAnswer(field_key=f.key, value=NEEDS_HUMAN, confidence=0.9, rationale="")
    llm = FakeLLM({"DraftAnswers": [DraftAnswers(answers=[reply])]})
    sheet = await map_answers([f], profile, master=master, llm=llm, job=NORTHWIND)
    assert sheet.answers == []
    [missing] = sheet.unanswered
    assert missing.field_key == f.key


DEMOGRAPHIC_CONSENT = (
    "By checking this box, I consent to Northwind collecting, storing, and processing my "
    "responses to the demographic data surveys above.*"
)


def demographic_box(label: str = DEMOGRAPHIC_CONSENT) -> FormField:
    return lone_box(label).model_copy(
        update={
            "key": "#gdpr_demographic_data_consent_given_1",
            "section": "US Demographic Questions",
        }
    )


@pytest.mark.parametrize(
    "f",
    [
        demographic_box(),
        demographic_box(
            "I consent to Northwind Inc collecting and processing my responses to the "
            "demographic questions below"
        ),
    ],
    ids=["greenhouse", "inc_questions_below"],
)
async def test_demographic_consent_is_ticked(
    profile: Profile, master: MasterResume, f: FormField
) -> None:
    llm = FakeLLM()
    sheet = await map_answers(
        [f], profile, master=master, llm=llm, job=NORTHWIND, tick_terms_boxes=True
    )
    assert sheet.unanswered == []
    [result] = sheet.answers
    assert llm.calls == []
    assert result.source == "default"
    assert result.value == [f.options[0]]


async def test_demographic_consent_stops_when_switch_off(
    profile: Profile, master: MasterResume
) -> None:
    f = demographic_box()
    reply = DraftAnswer(field_key=f.key, value=NEEDS_HUMAN, confidence=0.9, rationale="")
    llm = FakeLLM({"DraftAnswers": [DraftAnswers(answers=[reply])]})
    sheet = await map_answers([f], profile, master=master, llm=llm, job=NORTHWIND)
    assert sheet.answers == []
    [missing] = sheet.unanswered
    assert missing.field_key == f.key


_DEMOGRAPHIC_BASE = (
    "By checking this box, I consent to Northwind collecting, storing, and processing my "
    "responses to the demographic data surveys above"
)


@pytest.mark.parametrize(
    "f",
    [
        demographic_box(
            "I consent to Northwind processing my demographic responses and sharing them with "
            "third-party partners"
        ),
        demographic_box("I consent to Northwind keeping my data for future opportunities"),
        demographic_box(
            "By checking this box, I agree to allow Northwind to retain my data for future "
            "opportunities for employment for up to 365 days after the conclusion of "
            "consideration of my current application for employment."
        ),
        demographic_box(
            "By checking this box, I consent to Northwind and its affiliates collecting, "
            "storing, and processing my responses to the demographic data surveys above."
        ),
        demographic_box(f"{_DEMOGRAPHIC_BASE} for marketing purposes."),
        demographic_box(f"{_DEMOGRAPHIC_BASE} and to a background check."),
        demographic_box(f"{_DEMOGRAPHIC_BASE} and I certify my answers are true."),
        demographic_box(DEMOGRAPHIC_CONSENT.replace("Northwind", "Acme")),
        demographic_box().model_copy(update={"help_text": "Your answers may be shared."}),
        field(DEMOGRAPHIC_CONSENT, "radio", YES_NO),
        demographic_box().model_copy(update={"options": [DEMOGRAPHIC_CONSENT, "Send me alerts"]}),
        demographic_box().model_copy(update={"options": ["Yes", "No"]}),
    ],
    ids=[
        "third_party",
        "future_opportunities",
        "retention_consent",
        "affiliates",
        "marketing",
        "background_check",
        "certify",
        "other_company",
        "help_text",
        "radio",
        "two_options",
        "yes_no_checkboxes",
    ],
)
async def test_demographic_consent_stops_on_bundled_terms(
    profile: Profile, master: MasterResume, f: FormField
) -> None:
    assert demographic_consent_answer(f, "Northwind") is None
    reply = DraftAnswer(field_key=f.key, value=NEEDS_HUMAN, confidence=0.9, rationale="")
    llm = FakeLLM({"DraftAnswers": [DraftAnswers(answers=[reply])]})
    sheet = await map_answers(
        [f], profile, master=master, llm=llm, job=NORTHWIND, tick_terms_boxes=True
    )
    assert sheet.answers == []
    [missing] = sheet.unanswered
    assert missing.field_key == f.key


def test_demographic_consent_needs_a_company() -> None:
    assert demographic_consent_answer(demographic_box(), None) is None


OTHER_AGREEMENTS = [
    lone_box("I agree to receive SMS text messages about my application"),
    lone_box("I consent to have my interview recorded"),
    lone_box("I agree to the terms of interview recording"),
    lone_box("I agree to a background check as part of the terms and conditions"),
    lone_box("I accept the terms of the arbitration agreement and class action waiver"),
    lone_box("I certify that I am authorized to work in the U.S. and accept the terms"),
    lone_box("I certify the information provided is true, complete and accurate"),
    lone_box("I do not agree to the terms and conditions"),
    FormField(
        key="#multi",
        label="I agree to the terms",
        kind="checkbox",
        options=["I agree to the terms", "Send me job alerts"],
    ),
    lone_box("I agree to the terms and conditions", help_text="Includes binding arbitration."),
    lone_box(
        "I agree to the terms set forth above",
        help_text="I certify that I am legally authorized to work in the United States without "
        "sponsorship.",
    ),
    lone_box(
        "I acknowledge the above terms",
        help_text="I attest that the information I provided is true and accurate.",
    ),
    field("Do you accept the terms of this position?", "radio", YES_NO),
    field("Do you agree to the terms of this job?", "radio", YES_NO),
    lone_box(
        "I accept the terms and conditions",
        help_text="This position requires relocation to Austin, TX and up to 50% travel.",
    ),
    lone_box(
        "I accept the terms and conditions",
        help_text="Candidate must hold an active TS/SCI clearance.",
    ),
]


CERTIFY_ABOVE = (
    "I hereby certify that the information provided in resume and contained in this "
    "application form is true and correct to the best of my knowledge. I authorize the "
    "references provided, as well as all other individuals whom the Company contacts, to "
    "provide Northwind any and all information concerning my previous employment. Further I "
    "release all parties and persons from any and all liability for any damages."
)
POINTING_ABOVE = "I agree to the terms set forth above"
FIRST_PERSON_AND_RELEASES = [
    lone_box(POINTING_ABOVE, help_text="I declare that I have never been employed by Northwind."),
    lone_box(POINTING_ABOVE, help_text="I confirm I am legally able to work in the US."),
    lone_box(POINTING_ABOVE, help_text="I confirm I am at least 18."),
    lone_box(POINTING_ABOVE, help_text=CERTIFY_ABOVE),
    lone_box(
        POINTING_ABOVE,
        help_text="I authorize my past employers to share information about my employment "
        "with Northwind.",
    ),
    lone_box(
        POINTING_ABOVE,
        help_text="Northwind is released from any liability arising from this application.",
    ),
    lone_box(
        "I willingly accept the Terms and Conditions for submitting an application with Northwind*",
        help_text=CERTIFY_ABOVE,
    ),
    lone_box(POINTING_ABOVE),
    lone_box(
        POINTING_ABOVE, help_text="I meet the minimum qualifications listed in the job posting."
    ),
    lone_box(POINTING_ABOVE, help_text="I hold a bachelor's degree in the field listed."),
    lone_box(
        POINTING_ABOVE,
        help_text="I possess a valid driver's license and can lift 50 pounds.",
    ),
    lone_box(
        POINTING_ABOVE,
        help_text="I consent to Northwind verifying my employment history and education with "
        "my prior employers.",
    ),
    lone_box(
        POINTING_ABOVE,
        help_text="Northwind may contact my former supervisors and managers about my work.",
    ),
    lone_box(POINTING_ABOVE, help_text="I'd like Northwind to check my prior employment."),
    lone_box(
        POINTING_ABOVE,
        help_text="Northwind will not be liable for any damages arising from this application.",
    ),
    lone_box(
        POINTING_ABOVE,
        help_text="Applicants agree to hold Northwind harmless for any use of the information "
        "provided.",
    ),
    lone_box(
        POINTING_ABOVE,
        help_text="Northwind shall not be responsible for any loss arising from this application.",
    ),
    lone_box(POINTING_ABOVE, help_text="Please check this box to continue."),
]


@pytest.mark.parametrize("f", FIRST_PERSON_AND_RELEASES, ids=range(len(FIRST_PERSON_AND_RELEASES)))
async def test_terms_box_stops_on_first_person_statements_and_releases(
    profile: Profile, master: MasterResume, f: FormField
) -> None:
    assert terms_box_answer(f, "Northwind") is None
    reply = DraftAnswer(field_key=f.key, value=NEEDS_HUMAN, confidence=0.9, rationale="")
    llm = FakeLLM({"DraftAnswers": [DraftAnswers(answers=[reply])]})
    sheet = await map_answers(
        [f], profile, master=master, llm=llm, job=NORTHWIND, tick_terms_boxes=True
    )
    assert sheet.answers == []
    [missing] = sheet.unanswered
    assert missing.field_key == f.key


PRIVACY_ACK = (
    "By submitting an application, I acknowledge that I have read and understand the Northwind "
    "Candidate Privacy Notice."
)
PRIVACY_ACK_YOU = (
    "Please confirm that you have read and agree to Northwind's Recruitment Privacy Notice and "
    "Privacy Policy."
)
PRIVACY_ACK_YOU_HELP = "Recruitment Privacy Notice Privacy Policy"
PRIVACY_ACK_TICKED = [
    lone_box(PRIVACY_ACK),
    lone_box(PRIVACY_ACK_YOU, help_text=PRIVACY_ACK_YOU_HELP),
    FormField(
        key="#ack",
        label=PRIVACY_ACK_YOU,
        kind="select",
        options=["Select...", "Acknowledge/Confirm"],
        help_text=PRIVACY_ACK_YOU_HELP,
        required=True,
    ),
    FormField(
        key="#ack",
        label=PRIVACY_ACK,
        kind="select",
        options=["Select...", "Acknowledge/Confirm"],
        required=True,
    ),
    lone_box("I confirm I have read and agree to the Northwind Privacy Policy"),
    lone_box("I have read and agree to the Privacy Policy"),
    FormField(
        key="#ack", label=PRIVACY_ACK, kind="checkbox", options=["Acknowledge"], required=True
    ),
    FormField(
        key="#ack",
        label=PRIVACY_ACK,
        kind="select",
        options=["Select...", "I Accept / I Agree"],
        required=True,
    ),
]


@pytest.mark.parametrize("f", PRIVACY_ACK_TICKED, ids=range(len(PRIVACY_ACK_TICKED)))
async def test_privacy_read_ack_is_ticked(
    profile: Profile, master: MasterResume, f: FormField
) -> None:
    assert terms_box_answer(f, "Northwind") is not None
    llm = FakeLLM()
    sheet = await map_answers(
        [f], profile, master=master, llm=llm, job=NORTHWIND, tick_terms_boxes=True
    )
    assert sheet.unanswered == []
    [result] = sheet.answers
    assert llm.calls == []
    assert result.source == "default"
    assert result.value == ([f.options[-1]] if f.kind == "checkbox" else f.options[-1])


async def test_privacy_read_ack_on_a_lazy_dropdown_is_answered(
    profile: Profile, master: MasterResume
) -> None:
    # The real scan reads this react-select with no rows: they're only there once it's opened.
    f = FormField(key="#ack", label=PRIVACY_ACK, kind="combobox", options=[], required=True)
    answer = terms_box_answer(f, "Northwind")
    assert answer is not None
    assert answer.sole_row
    assert answer.only_among == sorted(_ACK_OPTIONS)
    llm = FakeLLM()
    sheet = await map_answers(
        [f], profile, master=master, llm=llm, job=NORTHWIND, tick_terms_boxes=True
    )
    assert sheet.unanswered == []
    [result] = sheet.answers
    assert llm.calls == []
    assert result.sole_row
    assert result.source == "default"


def _you_ack_combobox() -> FormField:
    return FormField(
        key="#ack",
        label=PRIVACY_ACK_YOU,
        kind="combobox",
        options=[],
        help_text=PRIVACY_ACK_YOU_HELP,
        required=True,
    )


async def test_second_person_privacy_read_ack_on_a_lazy_dropdown_is_answered(
    profile: Profile, master: MasterResume
) -> None:
    f = _you_ack_combobox()
    answer = terms_box_answer(f, "Northwind")
    assert answer is not None
    assert answer.sole_row
    assert "acknowledge confirm" in answer.only_among
    llm = FakeLLM()
    sheet = await map_answers(
        [f], profile, master=master, llm=llm, job=NORTHWIND, tick_terms_boxes=True
    )
    assert sheet.unanswered == []
    [result] = sheet.answers
    assert llm.calls == []
    assert result.source == "default"


async def test_second_person_privacy_read_ack_stops_when_switch_off(
    profile: Profile, master: MasterResume
) -> None:
    f = _you_ack_combobox()
    reply = DraftAnswer(field_key=f.key, value=NEEDS_HUMAN, confidence=0.9, rationale="")
    llm = FakeLLM({"DraftAnswers": [DraftAnswers(answers=[reply])]})
    sheet = await map_answers([f], profile, master=master, llm=llm, job=NORTHWIND)
    assert sheet.answers == []
    [missing] = sheet.unanswered
    assert missing.field_key == f.key


def test_plain_terms_box_on_a_lazy_dropdown_stays_unanswered() -> None:
    f = FormField(
        key="#terms",
        label="I accept the Northwind terms and conditions",
        kind="combobox",
        options=[],
        required=True,
    )
    assert terms_box_answer(f, "Northwind") is None


NEWSLETTER = (
    "Would you like to receive our newsletter? We'll send you updates, news, and exclusive "
    "content directly to your inbox."
)


async def test_newsletter_opt_in_on_a_lazy_dropdown_is_answered_no(
    profile: Profile, master: MasterResume
) -> None:
    # The real scan reads this react-select with no rows: they're only there once it's opened.
    f = FormField(key="#news", label=NEWSLETTER, kind="combobox", options=[], required=True)
    llm = FakeLLM()
    sheet = await map_answers(
        [f], profile, master=master, llm=llm, job=NORTHWIND, tick_terms_boxes=False
    )
    assert sheet.unanswered == []
    [result] = sheet.answers
    assert llm.calls == []
    assert result.value == "No"
    assert result.only_among == ["Yes", "No"]
    assert result.exact_name
    assert result.source == "default"


@pytest.mark.parametrize("kind", ["radio", "select"])
def test_newsletter_opt_in_picks_no_among_yes_no(kind: FieldKind) -> None:
    f = FormField(key="#news", label=NEWSLETTER, kind=kind, options=["Yes", "No"], required=True)
    answer = newsletter_answer(f, "Acme")
    assert answer is not None
    assert answer.value == "No"
    assert answer.only_among == []


@pytest.mark.parametrize(
    "label",
    [
        "Subscribe to our newsletter",
        "Do you want to receive marketing emails from Acme?",
        "Would you like to receive talent community emails from us?",
    ],
)
def test_other_plain_newsletter_wordings_are_answered_no(label: str) -> None:
    f = FormField(key="#n", label=label, kind="radio", options=["Yes", "No"])
    answer = newsletter_answer(f, "Acme")
    assert answer is not None
    assert answer.value == "No"


NEWSLETTER_OWN_RULE = [
    FormField(
        key="#n",
        label="Would you like to receive our newsletter and text message updates?",
        kind="radio",
        options=["Yes", "No"],
    ),
    FormField(
        key="#n",
        label="Would you like to receive our newsletter and allow us to share your data "
        "with partners?",
        kind="radio",
        options=["Yes", "No"],
    ),
    FormField(
        key="#n",
        label="Do you consent to us processing your personal data and sending our newsletter?",
        kind="radio",
        options=["Yes", "No"],
    ),
    FormField(
        key="#n",
        label="Would you like to receive job alerts and our newsletter?",
        kind="radio",
        options=["Yes", "No"],
    ),
    FormField(
        key="#n",
        label="Would you like email updates on your application status?",
        kind="radio",
        options=["Yes", "No"],
    ),
    FormField(
        key="#n",
        label="Would you like to receive our newsletter? Opt out any time.",
        kind="radio",
        options=["Yes", "No"],
    ),
    FormField(
        key="#n",
        label="Would you like to receive our newsletter?",
        help_text="We won't share your details with anyone.",
        kind="radio",
        options=["Yes", "No"],
    ),
    FormField(
        key="#n",
        label="Would you like to receive our newsletter? You can unsubscribe at any time.",
        kind="combobox",
        options=[],
    ),
    FormField(
        key="#n",
        label="Would you like to receive our newsletter?",
        kind="radio",
        options=["Yes", "No", "Maybe later"],
    ),
    FormField(
        key="#n",
        label="Would you like to receive our newsletter?",
        kind="checkbox",
        options=["Would you like to receive our newsletter?"],
    ),
    FormField(
        key="#n",
        label="Check if you do not want our newsletter",
        kind="checkbox",
        options=["Check if you do not want our newsletter"],
    ),
    FormField(key="#n", label="Newsletter", kind="radio", options=["Yes", "No"]),
    FormField(
        key="#n",
        label="Do you accept the terms and conditions and agree to receive our newsletter?",
        kind="radio",
        options=["Yes", "No"],
    ),
    FormField(
        key="#n",
        label="Do you agree to the Terms of Use and to receive marketing emails?",
        kind="radio",
        options=["Yes", "No"],
    ),
    FormField(
        key="#n",
        label="I acknowledge the code of conduct and would like to receive the newsletter",
        kind="radio",
        options=["Yes", "No"],
    ),
    FormField(
        key="#n",
        label="Would you like to receive our newsletter and be contacted by recruiters "
        "about this team?",
        kind="radio",
        options=["Yes", "No"],
    ),
    FormField(
        key="#n",
        label="Do you want to be considered for our Marketing Communications team?",
        kind="radio",
        options=["Yes", "No"],
    ),
    FormField(
        key="#n",
        label="Did you receive our newsletter?",
        kind="radio",
        options=["Yes", "No"],
    ),
    FormField(
        key="#n",
        label="Did you receive one of our marketing emails?",
        kind="radio",
        options=["Yes", "No"],
    ),
    FormField(
        key="#n",
        label="Would you like to be removed from our newsletter?",
        kind="radio",
        options=["Yes", "No"],
    ),
    FormField(
        key="#n",
        label="Would you like to be excluded from marketing emails?",
        kind="radio",
        options=["Yes", "No"],
    ),
]


@pytest.mark.parametrize("f", NEWSLETTER_OWN_RULE, ids=range(len(NEWSLETTER_OWN_RULE)))
def test_newsletter_like_questions_keep_their_own_rule(f: FormField) -> None:
    assert newsletter_answer(f, "Acme") is None


PRIVACY_ACK_STOPS = [
    lone_box(PRIVACY_ACK, help_text="I am at least 18 years old."),
    lone_box(PRIVACY_ACK, help_text="you consent to Northwind sharing your data"),
    lone_box(PRIVACY_ACK, help_text="Applicants must be at least 18."),
    lone_box(
        "I acknowledge that I have read and understand the privacy notice and I am at least 18"
    ),
    lone_box("I have read and understand the Acme privacy notice"),
    lone_box("I have read and agree to the privacy notice and arbitration agreement"),
    lone_box("Please confirm you have read the privacy notice and that you meet all requirements"),
    lone_box(PRIVACY_ACK_YOU, help_text="you consent to Northwind sharing your data"),
    lone_box(PRIVACY_ACK_YOU, help_text="Applicants must be at least 18."),
    lone_box("Please confirm that you have read and agree to Acme's Recruitment Privacy Notice"),
    FormField(
        key="#ack",
        label=PRIVACY_ACK_YOU,
        kind="select",
        options=["Select...", "Acknowledge/Confirm", "Decline"],
        required=True,
    ),
    FormField(
        key="#ack",
        label=PRIVACY_ACK,
        kind="select",
        options=["Select...", "I Accept", "I Decline"],
        required=True,
    ),
    FormField(
        key="#ack",
        label=PRIVACY_ACK,
        kind="checkbox",
        options=["Send me job alerts"],
        required=True,
    ),
]


@pytest.mark.parametrize("f", PRIVACY_ACK_STOPS, ids=range(len(PRIVACY_ACK_STOPS)))
async def test_privacy_read_ack_stops(profile: Profile, master: MasterResume, f: FormField) -> None:
    assert terms_box_answer(f, "Northwind") is None
    reply = DraftAnswer(field_key=f.key, value=NEEDS_HUMAN, confidence=0.9, rationale="")
    llm = FakeLLM({"DraftAnswers": [DraftAnswers(answers=[reply])]})
    sheet = await map_answers(
        [f], profile, master=master, llm=llm, job=NORTHWIND, tick_terms_boxes=True
    )
    assert sheet.answers == []
    [missing] = sheet.unanswered
    assert missing.field_key == f.key


async def test_privacy_read_ack_stops_when_switch_off(
    profile: Profile, master: MasterResume
) -> None:
    f = lone_box(PRIVACY_ACK)
    reply = DraftAnswer(field_key=f.key, value=NEEDS_HUMAN, confidence=0.9, rationale="")
    llm = FakeLLM({"DraftAnswers": [DraftAnswers(answers=[reply])]})
    sheet = await map_answers([f], profile, master=master, llm=llm, job=NORTHWIND)
    assert sheet.answers == []
    [missing] = sheet.unanswered
    assert missing.field_key == f.key


TERMS_ACK_LABEL = "Terms of Use & Privacy Agreement"
# As the Ashby adapter extracts it: the <p>s are joined with no space between them.
TERMS_ACK_HELP = (
    "Notice of Privacy Policy"
    "By submitting my application, I confirm that I have read and understand the Privacy "
    "Policy, and agree to be bound by it."
    "Acceptance of Terms of Use"
    "By clicking \u201cYes\u201d below, I confirm that I have read and understand the Terms "
    "of Use, and agree to be bound by them."
)
ACME = JobContext(title="Engineer", company="Acme", description="")


def terms_ack_field(
    label: str = TERMS_ACK_LABEL,
    help_text: str | None = TERMS_ACK_HELP,
    options: list[str] | None = None,
    required: bool = True,
) -> FormField:
    return FormField(
        key="#terms",
        label=label,
        kind="radio",
        options=["Yes", "No"] if options is None else options,
        required=required,
        help_text=help_text,
    )


async def test_terms_read_ack_help_text_answers_yes(profile: Profile, master: MasterResume) -> None:
    f = terms_ack_field()
    assert terms_read_ack_answer(f, "Acme") is not None
    llm = FakeLLM()
    sheet = await map_answers([f], profile, master=master, llm=llm, job=ACME, tick_terms_boxes=True)
    assert sheet.unanswered == []
    [result] = sheet.answers
    assert (result.value, result.source) == ("Yes", "default")
    assert llm.calls == []


async def test_terms_read_ack_stops_when_switch_off(profile: Profile, master: MasterResume) -> None:
    f = terms_ack_field()
    reply = DraftAnswer(field_key=f.key, value=NEEDS_HUMAN, confidence=0.9, rationale="")
    llm = FakeLLM({"DraftAnswers": [DraftAnswers(answers=[reply])]})
    sheet = await map_answers([f], profile, master=master, llm=llm, job=ACME)
    assert sheet.answers == []
    [missing] = sheet.unanswered
    assert missing.field_key == f.key


TERMS_ACK_STOPS = [
    terms_ack_field(help_text=TERMS_ACK_HELP + ", and that all information I provided is accurate"),
    terms_ack_field(help_text=TERMS_ACK_HELP + " I agree to arbitration."),
    terms_ack_field(help_text=TERMS_ACK_HELP + " You confirm you are at least 18."),
    terms_ack_field(
        help_text=TERMS_ACK_HELP.replace("understand the Privacy", "understand the Globex Privacy")
    ),
    terms_ack_field(label="Do you agree?"),
    terms_ack_field(required=False),
    terms_ack_field(options=["Agree", "Disagree"]),
    terms_ack_field(help_text="Notice of Privacy Policy. Please review our terms of use."),
]


@pytest.mark.parametrize("f", TERMS_ACK_STOPS, ids=range(len(TERMS_ACK_STOPS)))
async def test_terms_read_ack_stops(profile: Profile, master: MasterResume, f: FormField) -> None:
    assert terms_read_ack_answer(f, "Acme") is None
    reply = DraftAnswer(field_key=f.key, value=NEEDS_HUMAN, confidence=0.9, rationale="")
    llm = FakeLLM({"DraftAnswers": [DraftAnswers(answers=[reply])]})
    sheet = await map_answers([f], profile, master=master, llm=llm, job=ACME, tick_terms_boxes=True)
    assert sheet.answers == []
    [missing] = sheet.unanswered
    assert missing.field_key == f.key


SECOND_PERSON_CLAIMS = [
    lone_box(
        "I accept the terms and conditions",
        help_text="By checking this box, you agree you meet the minimum qualifications",
    ),
    lone_box(
        "I accept the terms and conditions",
        help_text="You agree that you have a bachelor's degree",
    ),
    lone_box(
        "I accept the terms and conditions",
        help_text="you agree Northwind may contact your past managers",
    ),
    lone_box(
        "I accept the terms and conditions",
        help_text="You consent to Northwind checking your prior work history",
    ),
    lone_box(
        "I accept the terms and conditions",
        help_text="By submitting this application, you agree that all information provided is "
        "complete and correct.",
    ),
    lone_box(
        "I accept the terms and conditions",
        help_text="You must be at least 18 years of age to apply.",
    ),
    lone_box(
        "I accept the terms and conditions",
        help_text="By checking this box, you agree to the Terms and Conditions and have a valid "
        "driver's license.",
    ),
    lone_box(
        "I accept the terms and conditions",
        help_text="You understand that false or misleading information may result in "
        "disqualification.",
    ),
    lone_box(
        "I accept the terms and conditions",
        help_text="By checking this box, you agree to submit to a pre-employment physical exam.",
    ),
    lone_box(
        "I accept the terms and conditions",
        help_text="By checking this box, you agree to be contacted by phone or email about "
        "other roles.",
    ),
    lone_box(
        "I accept the terms and conditions",
        help_text="By checking this box, you agree to receive emails about future job "
        "opportunities.",
    ),
]


@pytest.mark.parametrize("f", SECOND_PERSON_CLAIMS, ids=range(len(SECOND_PERSON_CLAIMS)))
async def test_terms_box_stops_on_second_person_claims(
    profile: Profile, master: MasterResume, f: FormField
) -> None:
    assert terms_box_answer(f, "Northwind") is None
    reply = DraftAnswer(field_key=f.key, value=NEEDS_HUMAN, confidence=0.9, rationale="")
    llm = FakeLLM({"DraftAnswers": [DraftAnswers(answers=[reply])]})
    sheet = await map_answers(
        [f], profile, master=master, llm=llm, job=NORTHWIND, tick_terms_boxes=True
    )
    assert sheet.answers == []
    [missing] = sheet.unanswered
    assert missing.field_key == f.key


THIRD_PERSON_REQUIREMENTS = [
    lone_box(
        "I accept the terms and conditions",
        help_text="Applicants must be at least 18 years old.",
    ),
    lone_box(
        "I accept the terms and conditions",
        help_text="Candidates must hold a valid driver's license.",
    ),
    lone_box(
        "I accept the terms and conditions",
        help_text="Applicants are required to have a bachelor's degree.",
    ),
    lone_box(
        "I accept the terms and conditions",
        help_text="Candidates need to have a valid driver's license.",
    ),
    lone_box("Applicants must be at least 18 and accept the terms"),
    lone_box(
        "I accept the terms and conditions",
        help_text="Candidates will need to have a valid driver's license.",
    ),
    lone_box(
        "I accept the terms and conditions",
        help_text="Applicants for this role need to have a valid license.",
    ),
    lone_box(
        "I accept the terms and conditions",
        help_text="Applicants must currently be located in Canada.",
    ),
    lone_box(
        "I accept the terms and conditions",
        help_text="Applicants are expected to have a degree.",
    ),
]


@pytest.mark.parametrize("f", THIRD_PERSON_REQUIREMENTS, ids=range(len(THIRD_PERSON_REQUIREMENTS)))
async def test_terms_box_stops_on_third_person_requirements(
    profile: Profile, master: MasterResume, f: FormField
) -> None:
    assert terms_box_answer(f, "Northwind") is None
    reply = DraftAnswer(field_key=f.key, value=NEEDS_HUMAN, confidence=0.9, rationale="")
    llm = FakeLLM({"DraftAnswers": [DraftAnswers(answers=[reply])]})
    sheet = await map_answers(
        [f], profile, master=master, llm=llm, job=NORTHWIND, tick_terms_boxes=True
    )
    assert sheet.answers == []
    [missing] = sheet.unanswered
    assert missing.field_key == f.key


def test_terms_box_with_help_text_may_point_at_it() -> None:
    f = lone_box(POINTING_ABOVE, help_text="Northwind may update these terms from time to time.")
    assert terms_box_answer(f, "Northwind") is not None


@pytest.mark.parametrize("f", OTHER_AGREEMENTS, ids=lambda f: f.label[:50])
async def test_terms_box_leaves_other_agreements_alone(
    profile: Profile, master: MasterResume, f: FormField
) -> None:
    assert terms_box_answer(f, "Northwind") is None
    reply = DraftAnswer(field_key=f.key, value=NEEDS_HUMAN, confidence=0.9, rationale="")
    llm = FakeLLM({"DraftAnswers": [DraftAnswers(answers=[reply])]})
    sheet = await map_answers(
        [f], profile, master=master, llm=llm, job=NORTHWIND, tick_terms_boxes=True
    )
    assert sheet.answers == []
    [missing] = sheet.unanswered
    assert missing.field_key == f.key


async def test_saved_answer_beats_terms_box(
    profile: Profile, master: MasterResume, monkeypatch: pytest.MonkeyPatch
) -> None:
    f = field("Do you agree to the Terms of Use?", "radio", YES_NO)
    saved = with_bank(profile, BankAnswer(patterns=[f.label], answer="No", kind="yes_no"))
    sheet = await map_answers(
        [f], saved, master=master, llm=FakeLLM(), job=NORTHWIND, tick_terms_boxes=True
    )
    assert [(a.value, a.source) for a in sheet.answers] == [("No", "answer_bank")]

    asked = lambda label, profile, company: BY_ID["onsite"]  # noqa: E731
    monkeypatch.setattr("teky.apply.answers.asked_each_time", asked)
    sheet = await map_answers(
        [f], profile, master=master, llm=FakeLLM(), job=NORTHWIND, tick_terms_boxes=True
    )
    assert sheet.answers == []
    assert "answer this yourself" in sheet.unanswered[0].reason


WARRANTY = (
    "By submitting my application, I represent and warrant, under penalty of law, that all "
    "information provided in this application (and in any follow-up information requests "
    "throughout my engagement with Northwind) is true, complete, and accurate and does not "
    "misrepresent or omit any material facts. I understand that using AI to fabricate or "
    "misrepresent my identity, work experience, skills, or qualifications will result in "
    "immediate disqualification from consideration.*"
)
AGREE_OPTIONS = ["Select...", "I Agree", "I Disagree"]


def warranty_field(
    label: str = WARRANTY,
    kind: FieldKind = "combobox",
    options: list[str] | None = None,
    help_text: str | None = None,
) -> FormField:
    return FormField(
        key="#warranty",
        label=label,
        kind=kind,
        options=AGREE_OPTIONS if options is None else options,
        required=True,
        help_text=help_text,
    )


async def warranty_sheet(
    f: FormField, profile: Profile, master: MasterResume, switch: bool
) -> tuple[AnswerSheet, FakeLLM]:
    reply = DraftAnswer(field_key=f.key, value=NEEDS_HUMAN, confidence=0.9, rationale="")
    llm = FakeLLM({"DraftAnswers": [DraftAnswers(answers=[reply])]})
    sheet = await map_answers(
        [f], profile, master=master, llm=llm, job=NORTHWIND, tick_terms_boxes=switch
    )
    return sheet, llm


@pytest.mark.parametrize(
    ("f", "value"),
    [
        (warranty_field(), "I Agree"),
        (
            warranty_field(
                "I certify that the information I have provided in this application is true "
                "and accurate.",
                "radio",
                ["Yes, I agree", "No, I disagree"],
            ),
            "Yes, I agree",
        ),
        (
            warranty_field(
                "By submitting this application, I represent and warrant that all information "
                "provided is true, complete and accurate.",
                "select",
                ["I Agree"],
            ),
            "I Agree",
        ),
    ],
    ids=["karat-wording", "radio-certify", "lone-agree-option"],
)
async def test_accuracy_warranty_is_agreed(
    profile: Profile, master: MasterResume, f: FormField, value: str
) -> None:
    assert terms_box_answer(f, "Northwind") is None
    sheet, llm = await warranty_sheet(f, profile, master, switch=True)
    assert [(a.value, a.source) for a in sheet.answers] == [(value, "default")]
    assert llm.calls == []


async def test_accuracy_warranty_stops_when_switch_off(
    profile: Profile, master: MasterResume
) -> None:
    f = warranty_field()
    sheet, _ = await warranty_sheet(f, profile, master, switch=False)
    assert sheet.answers == []
    [missing] = sheet.unanswered
    assert missing.field_key == f.key


@pytest.mark.parametrize(
    "f",
    [
        warranty_field(
            "I represent and warrant that I am at least 18 and that all information is true"
        ),
        warranty_field("I certify I did not use AI to write my answers"),
        warranty_field(
            "I represent and warrant that all information provided is true and that I am "
            "authorized to work in the US"
        ),
        warranty_field(
            "I represent that all information provided is accurate and I authorize Northwind "
            "to verify it with my former employers"
        ),
        warranty_field(
            WARRANTY.replace(
                "will result in immediate disqualification",
                "I have not used AI and meet all requirements",
            )
        ),
        warranty_field(
            "I represent and warrant, under penalty of perjury, that all information provided "
            "is true"
        ),
        warranty_field(help_text="I consent to a background check."),
        warranty_field(options=["Select...", "Yes", "No"]),
        warranty_field(WARRANTY.replace("Northwind", "Acme")),
        warranty_field(
            "I consent to the release of all information provided, which is true and accurate"
        ),
        warranty_field(
            "I represent and warrant that all information is true. I understand that using AI "
            "will result in immediate disqualification."
        ),
        warranty_field(
            "I represent and warrant that all information is true. I understand that use of AI "
            "in this application will result in disqualification."
        ),
        warranty_field(
            "I represent and warrant that all information is true. I understand that any use "
            "of AI will result in disqualification."
        ),
    ],
    ids=range(13),
)
async def test_accuracy_warranty_stops_on_other_claims(
    profile: Profile, master: MasterResume, f: FormField
) -> None:
    assert accuracy_warranty_answer(f, "Northwind") is None
    sheet, _ = await warranty_sheet(f, profile, master, switch=True)
    assert sheet.answers == []
    [missing] = sheet.unanswered
    assert missing.field_key == f.key
