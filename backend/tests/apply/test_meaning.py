import pytest

from teky.apply.answers.meaning import (
    MeaningVerdicts,
    _reused_answer,
    classify,
    plainly_different,
    reusable,
    reuse_allowed,
    reuse_barred,
    same_fit,
)
from teky.apply.answers.questionnaire import HOW_FOUND, RELOCATE, SALARY, SMS_OPT_IN
from teky.apply.form import FormField
from teky.apply.profile import BankAnswer, Profile
from teky.apply.sheet import norm

YES_NO = ["Yes", "No"]
COMPANY = "Northwind Traders"


def field(
    label: str,
    kind: str = "radio",
    options: list[str] | None = None,
    key: str = "#q",
    help_text: str | None = None,
) -> FormField:
    if options is None:
        options = YES_NO if kind in ("radio", "select") else []
    return FormField.model_validate(
        {"key": key, "label": label, "kind": kind, "options": options, "help_text": help_text}
    )


@pytest.mark.parametrize(
    "label",
    [
        "Are you willing to travel up to 25% of the time for client visits?",
        "Are you comfortable working on-site in Arlington, VA three days a week?",
        "What is the highest level of education you have completed?",
        "Which programming language are you most comfortable coding in?",
        "Have you used AI coding assistants such as Copilot in your daily work?",
        "Are you an EU citizen?",
        "Would you be open to relocating to Denver, CO?",
    ],
)
def test_facts_and_preferences_may_reuse(label: str, profile: Profile) -> None:
    assert reuse_allowed(field(label), COMPANY, profile)


def test_a_short_text_answer_may_reuse(profile: Profile) -> None:
    notice = field("How much notice do you need to give your current employer?", kind="text")

    assert reuse_allowed(notice, COMPANY, profile)


@pytest.mark.parametrize(
    "f",
    [
        field("Can we send you text messages about your application?"),
        field("I agree to receive updates by SMS or WhatsApp at the number above", "checkbox"),
        field("Would you like to hear from our recruiters via WhatsApp?"),
        field(
            "Our interviews may use an AI note-taker. Do you consent to AI transcription of "
            "your interviews?"
        ),
        field(
            "Do you agree to the arbitration program described below?",
            help_text="You waive the right to a jury trial.",
        ),
        field(
            "Please review the terms of the program and choose an answer below",
            help_text=("By continuing you agree that we may run a criminal background check."),
        ),
        field("I have read and accept the terms and conditions", "checkbox", ["I accept"]),
        field("I certify that the information in this application is true and complete"),
        field("Please acknowledge the candidate privacy notice for this process"),
        field("I authorize the company to contact my references"),
        field("Opt in to job alerts for similar roles", "checkbox", ["Opt in"]),
        field("Recording consent", key="#_systemfield_recording_consent"),
    ],
)
def test_kept_consents_never_reuse(f: FormField, profile: Profile) -> None:
    assert reuse_barred(f, COMPANY, profile) is not None


@pytest.mark.parametrize(
    "label",
    [
        "Have you interviewed with Northwind in the last year?",
        "Have you interviewed with us in the last twelve months?",
        "What excites you about this role on our platform team?",
        "Why do you want to join our engineering organization?",
    ],
)
def test_questions_about_this_company_or_job_never_reuse(label: str, profile: Profile) -> None:
    assert reuse_barred(field(label, "text"), COMPANY, profile) is not None


def test_a_question_he_answers_each_time_never_reuses(profile: Profile) -> None:
    label = "Do you currently hold an active U.S. government security clearance?"
    each_time = profile.model_copy(update={"ask_each_time": ["clearance"]})

    assert reuse_barred(field(label), COMPANY, profile) is None
    assert reuse_barred(field(label), COMPANY, each_time) is not None


@pytest.mark.parametrize(
    "f",
    [
        field("What are your salary expectations for this position?", "text"),
        field("Desired base pay (USD)", "text"),
        field("Is the posted compensation range of $90,000 acceptable to you?"),
        field("Tell us about a project you are proud of", "textarea"),
        field("Describe a time you disagreed with a teammate", "text"),
        field("Please paste your cover letter for our hiring team", "text"),
        field("Upload a copy of your degree transcript please", "file"),
        field("Do you identify as a member of a protected veteran class?"),
        field("Notice", "text"),
    ],
)
def test_salary_essays_files_and_eeo_never_reuse(f: FormField, profile: Profile) -> None:
    assert reuse_barred(f, COMPANY, profile) is not None


@pytest.mark.parametrize(
    ("a", "b"),
    [
        (
            "Do you have at least 2 years of professional experience with Python?",
            "Do you have at least 5 years of professional experience with Python?",
        ),
        (
            "Do you have at least two years of experience with Python?",
            "Do you have at least 3 years of experience with Python?",
        ),
        (
            "Are you comfortable working on-site in Arlington, VA three days a week?",
            "Are you comfortable working on-site in Austin, TX three days a week?",
        ),
        (
            "Are you able to work from our Denver office?",
            "Are you able to work from our office in Boston?",
        ),
        (
            "Are you willing to travel up to 25% of the time?",
            "Are you willing to travel up to 50% of the time?",
        ),
        (
            "Are you comfortable working on-site in Arlington three days a week?",
            "Are you comfortable working on-site three days a week?",
        ),
    ],
)
def test_a_different_number_or_place_is_plainly_different(a: str, b: str) -> None:
    assert plainly_different(a, b)
    assert plainly_different(b, a)


@pytest.mark.parametrize(
    ("a", "b"),
    [
        (
            "Do you have at least 2 years of experience with Python?",
            "Do you have two or more years of experience with Python?",
        ),
        ("Are you willing to travel?", "Are You Willing To Travel?"),
        ("Are you a U.S. citizen?", "Are you a US citizen?"),
        (
            "Are you comfortable working on-site in Arlington, VA?",
            "Would you be comfortable working on-site in Arlington, VA?",
        ),
        ("What is your notice period?", "How much notice do you need to give?"),
    ],
)
def test_the_same_numbers_and_places_are_left_to_the_meaning_check(a: str, b: str) -> None:
    assert not plainly_different(a, b)


def remembered(label: str, answer: str = "Yes", **kw: object) -> BankAnswer:
    return BankAnswer.model_validate(
        {"patterns": [label], "answer": answer, "kind": "choice", "strict": True, **kw}
    )


def test_a_remembered_fact_or_preference_is_reusable(profile: Profile) -> None:
    travel = remembered("are you willing to travel up to 25 of the time")
    assert reusable(travel, field("Would you be able to travel up to 25% of the time?"), profile)
    notice = remembered("what is your notice period", "2 weeks", question="notice_period")
    assert reusable(notice, field("How much notice do you need to give?", "text"), profile)


@pytest.mark.parametrize(
    "entry",
    [
        remembered("recording consent", field="_systemfield_recording_consent"),
        remembered("can we text you about your application", question=SMS_OPT_IN),
        remembered("how did you hear about us", "A friend", question=HOW_FOUND),
        remembered("are you willing to relocate", question=RELOCATE),
        remembered("what are your salary expectations", "100000", question=SALARY),
        remembered("do you consent to ai transcription of your interviews"),
        remembered("i agree to the terms and conditions"),
        remembered("may we send you whatsapp messages about new roles"),
        remembered("what are your salary expectations for the role", "100000"),
    ],
)
def test_kept_consents_and_profile_answers_are_not_reusable(
    entry: BankAnswer, profile: Profile
) -> None:
    assert not reusable(entry, field(entry.patterns[0]), profile)


@pytest.mark.parametrize(
    "f",
    [
        field("Do you meet the minimum qualifications listed in the job description?"),
        field("Do you meet the basic qualifications for the position?"),
        field("Can you work the schedule described in the job posting?"),
        field("Are you able to take part in the on-call rotation described above?"),
        field("Can you perform the essential functions with or without accommodation?"),
    ],
)
def test_questions_about_this_jobs_requirements_never_reuse(f: FormField, profile: Profile) -> None:
    assert reuse_barred(f, COMPANY, profile) is not None


@pytest.mark.parametrize(
    "label",
    [
        "Have you applied to this company in the last 6 months?",
        "Have you applied for a position at our company before?",
        "Have you ever been employed by us?",
        "Have you worked for our organization before?",
        "Have you previously applied for any role here?",
        "Have you held a role at this employer?",
        "What draws you to our mission?",
        "Who referred you to this opening?",
    ],
)
def test_questions_about_an_unnamed_company_never_reuse(label: str, profile: Profile) -> None:
    assert reuse_barred(field(label, "text"), COMPANY, profile) is not None


@pytest.mark.parametrize(
    "f",
    [
        field("Is it OK if we use an AI notetaker during your interviews?"),
        field(
            "Our interviewers may use Otter.ai to transcribe the conversation. Are you OK with "
            "this?"
        ),
        field("How would you prefer to be contacted?", options=["Text message", "Email", "Phone"]),
        field(
            "Please review the at-will employment statement below",
            options=["I acknowledge", "I do not acknowledge"],
        ),
        field("By agreeing below you allow us to process your data", options=["Yes"]),
        field("Are you willing to travel up to 25% of the time?", "select", ["Yes"]),
        field("Is it OK to contact you by txt or iMessage?"),
        field("Have you reviewed the privacy policy for applicants?"),
        field("Do you meet the conditions set out in the terms?"),
    ],
)
def test_consents_in_options_or_other_words_never_reuse(f: FormField, profile: Profile) -> None:
    assert reuse_barred(f, COMPANY, profile) is not None


@pytest.mark.parametrize(
    "label",
    [
        "Are you comfortable with a starting range of $90,000 to $110,000 per year?",
        "Would a base of $120k plus equity work for you?",
        "What is your current or most recent annual base?",
        "Is a bonus or OTE structure important to you?",
        "Would you accept 45 dollars per hour?",
    ],
)
def test_pay_in_any_words_never_reuses(label: str, profile: Profile) -> None:
    assert reuse_barred(field(label, "text"), COMPANY, profile) is not None


@pytest.mark.parametrize(
    ("asked", "label"),
    [
        ("clearance", "Do you have an active Secret or Top Secret clearance?"),
        ("clearance", "Do you currently hold a DoD security clearance?"),
        ("former_employee", "Have you ever worked here before?"),
        ("former_employee", "Were you previously employed by any Northwind Traders subsidiary?"),
    ],
)
def test_a_rewording_of_a_question_he_answers_each_time_never_reuses(
    asked: str, label: str, profile: Profile
) -> None:
    each_time = profile.model_copy(update={"ask_each_time": [asked]})

    assert reuse_barred(field(label), COMPANY, each_time) is not None


@pytest.mark.parametrize(
    "label",
    [
        "Is a hybrid schedule of three office days a week acceptable to you?",
        "What is your educational background?",
        "Please confirm you are willing to travel up to 25% of the time",
    ],
)
def test_plain_facts_that_look_like_other_words_may_reuse(label: str, profile: Profile) -> None:
    assert reuse_barred(field(label), COMPANY, profile) is None


@pytest.mark.parametrize(
    "f",
    [
        field("Please confirm you understand this offer is contingent on a background check"),
        field("Please confirm that you agree to these terms"),
    ],
)
def test_confirming_a_consent_still_never_reuses(f: FormField, profile: Profile) -> None:
    assert reuse_barred(f, COMPANY, profile) is not None


@pytest.mark.parametrize(
    ("a", "b"),
    [
        ("Are you willing to work 1st shift?", "Are you willing to work 2nd shift?"),
        ("Are you willing to work first shift?", "Are you willing to work second shift?"),
        (
            "Do you have fifteen years of experience?",
            "Do you have fourteen years of experience?",
        ),
        ("Would you travel forty percent of the time?", "Would you travel sixty percent?"),
    ],
)
def test_ordinals_and_other_number_words_are_plainly_different(a: str, b: str) -> None:
    assert plainly_different(a, b)


@pytest.mark.parametrize(
    ("a", "b"),
    [
        (
            "Are you open to working in-person in one of our offices?",
            "Are you open to working in person in an office?",
        ),
        ("Which one of these languages do you know best?", "Which language do you know best?"),
        ("Are you willing to work 1st shift?", "Are you willing to work first shift?"),
    ],
)
def test_one_as_a_pronoun_is_not_a_number(a: str, b: str) -> None:
    assert not plainly_different(a, b)


@pytest.mark.parametrize(
    "entry",
    [
        remembered("how did you hear about this job", "LinkedIn"),
        remembered("what are your pronouns", "they them"),
        remembered("what is your gender", "Prefer not to say"),
        remembered("why do you want to work at this company", "Because"),
        remembered("tell us about a project you are proud of", "A compiler"),
        remembered("have you applied to this company before", "No"),
        remembered("do you meet the minimum qualifications for the position"),
        remembered("is it ok if we use an ai notetaker during your interviews"),
        remembered("would a base of 120k plus equity work for you"),
        remembered(
            "what is your notice period",
            " ".join(["I would need to wrap up my current projects first"] * 3),
        ),
    ],
)
def test_hand_written_answers_face_the_field_bars(entry: BankAnswer, profile: Profile) -> None:
    assert not reusable(entry, field(entry.patterns[0]), profile)


@pytest.mark.parametrize(
    ("asked", "entry"),
    [
        ("notice_period", remembered("what is your notice period", "2 weeks")),
        ("notice_period", remembered("notice period", "2 weeks", question="notice_period")),
        ("onsite", remembered("are you comfortable working on site three days a week")),
    ],
)
def test_an_answer_he_gives_each_time_is_not_reusable(
    asked: str, entry: BankAnswer, profile: Profile
) -> None:
    each_time = profile.model_copy(update={"ask_each_time": [asked]})
    same = field(entry.patterns[0])

    assert reusable(entry, same, profile)
    assert not reusable(entry, same, each_time)


def test_an_answer_about_working_here_before_is_not_reusable(profile: Profile) -> None:
    entry = remembered("have you ever worked here before")

    assert not reusable(entry, field(entry.patterns[0]), profile)


@pytest.mark.parametrize(
    "f",
    [
        field("Do you have 5 years of Python experience required for this role?"),
        field("Do you have at least 3 years of Kubernetes experience as required?"),
        field("Have you applied to this company before?", "text"),
        field("Would you like to work with us?"),
        field("Have you interviewed with our team in the past?"),
        field("Have you ever applied for a job here?"),
        field("Is it OK if an AI notetaker joins your interviews?"),
        field("Can our interview tool transcribe your answers?"),
        field("What is your highest level of education?", "select", []),
        field("Are you willing to travel?", "checkbox", ["Yes"]),
        field("I accept that this role requires travel"),
        field("I acknowledge that I may be asked to relocate"),
        field("Would 120k base plus equity work for you if you relocate?", "text"),
        field("What is your expected base if this role is hybrid?", "text"),
        field("Please confirm you are willing to share your data with third parties"),
        field("Please confirm you are willing to be contacted by phone"),
        field("Please confirm you are willing to sign an NDA"),
        field("Please confirm you are comfortable with an AI interviewer"),
        field("Confirm you are open to us contacting you about future roles"),
        field("Do you know anyone who works at the company?"),
        field("Have you ever worked at the company?"),
        field("Do you have relatives working at this firm?"),
        field("Are you a current employee?"),
        field("Have you worked in our offices before?"),
        field("Can you work the shift mentioned above?"),
        field("Do you possess the skills required?"),
        field("May we contact you about future opportunities?"),
        field("May we keep your resume on file?"),
        field("Can we use AI to help summarize your interview?"),
        field("Is 45 dollars an hour acceptable?"),
        field("What is your current total comp?", "text"),
        field("Are you authorized to work in the United States without sponsorship?"),
        field("What is your educational background?", "text"),
        field("Are you willing to relocate or travel up to 50% of the time?"),
    ],
)
def test_only_the_named_topics_may_reuse(f: FormField, profile: Profile) -> None:
    assert not reuse_allowed(f, COMPANY, profile)


def test_a_question_he_answers_each_time_is_not_allowed_even_in_a_topic(
    profile: Profile,
) -> None:
    label = "Are you comfortable working on-site three days a week?"
    each_time = profile.model_copy(update={"ask_each_time": ["onsite"]})

    assert reuse_allowed(field(label), COMPANY, profile)
    assert not reuse_allowed(field(label), COMPANY, each_time)


@pytest.mark.parametrize(
    ("saved", "label"),
    [
        ("are you willing to travel up to 25 of the time", "Is 25% travel acceptable to you?"),
        ("are you willing to relocate", "Would you consider relocating for work?"),
        (
            "are you comfortable working on site in austin tx three days a week",
            "Can you work on-site in Austin, TX three days a week?",
        ),
        ("how much notice do you need to give", "What is your notice period?"),
        (
            "what is the highest level of education you have completed",
            "What is the highest degree you have earned?",
        ),
        (
            "what is your preferred programming language",
            "Which coding language are you strongest in?",
        ),
        (
            "have you used ai coding assistants such as copilot",
            "Do you have experience using AI coding assistants like Copilot?",
        ),
        ("are you an eu citizen", "Are you an EU citizen or national?"),
    ],
)
def test_a_saved_answer_in_the_same_topic_is_reusable(
    saved: str, label: str, profile: Profile
) -> None:
    assert reuse_allowed(field(label), COMPANY, profile)
    assert reusable(remembered(saved), field(label), profile)


@pytest.mark.parametrize(
    ("saved", "label"),
    [
        ("are you willing to travel up to 25 of the time", "Are you willing to relocate?"),
        ("are you willing to relocate", "Are you willing to travel?"),
        ("what is your notice period", "What is the highest level of education you completed?"),
        ("are you an eu citizen", "Are you comfortable working on-site three days a week?"),
        (
            "what is your preferred programming language",
            "Have you used AI coding tools such as Copilot?",
        ),
    ],
)
def test_a_saved_answer_from_another_topic_is_not_reusable(
    saved: str, label: str, profile: Profile
) -> None:
    assert not reusable(remembered(saved), field(label), profile)


@pytest.mark.parametrize(
    ("saved", "label"),
    [
        (
            "are you comfortable working on site in austin three days a week",
            "Are you comfortable working on-site in Boston three days a week?",
        ),
        ("are you willing to travel up to 25 of the time", "Willing to travel up to 50%?"),
        ("are you a us citizen", "Are you an EU citizen?"),
    ],
)
def test_a_saved_answer_about_another_place_or_number_is_not_reusable(
    saved: str, label: str, profile: Profile
) -> None:
    assert not reusable(remembered(saved), field(label), profile)


@pytest.mark.parametrize(
    "entry",
    [
        remembered("please confirm you are willing to share your data with third parties"),
        remembered("may we keep your resume on file"),
        remembered("do you know anyone who works at the company"),
        remembered("are you authorized to work in the united states without sponsorship"),
    ],
)
def test_a_saved_answer_outside_the_topics_is_not_reusable(
    entry: BankAnswer, profile: Profile
) -> None:
    assert not reusable(entry, field("Are you willing to travel up to 25% of the time?"), profile)


@pytest.mark.parametrize(
    "label",
    [
        "Are you willing to travel and share your data with partners?",
        "Are you willing to travel and be contacted by recruiters?",
        "Are you open to working onsite and being contacted by phone?",
        "May we share your profile with hiring managers if you are willing to travel?",
        "Please confirm you are willing to work onsite and sign an NDA",
        "Do you currently work in one of our offices?",
        "Do you currently work at one of our offices?",
        "Are you based in one of our offices today?",
        "Are you proficient in the programming languages required?",
        "Do you meet the minimum programming language requirements?",
        "Does your highest level of education meet the minimum requirements?",
        "Have you used ChatGPT or other AI tools to help write your application?",
        "Are you using AI tools to complete this assessment?",
        "Have you used AI tools to answer any of these questions?",
        "Do you have experience with hybrid cloud environments?",
        "Have you provided on-site customer support?",
        "Have you worked in a hybrid role before?",
        "Do you hold citizenship in any country other than the US?",
        "Will you provide proof of citizenship upon hire?",
    ],
)
def test_a_family_phrase_inside_a_longer_question_is_not_enough(
    label: str, profile: Profile
) -> None:
    assert not reuse_allowed(field(label), COMPANY, profile)
    assert not reusable(remembered(norm(label)), field(label), profile)


@pytest.mark.parametrize(
    ("saved", "label"),
    [
        (
            "are you willing to travel and share your data with partners",
            "Are you willing to travel?",
        ),
        (
            "are you comfortable working in one of our offices",
            "Do you currently work in one of our offices?",
        ),
        ("are you a us citizen", "Do you hold citizenship in any country other than the US?"),
        (
            "are you comfortable working on site in austin three days a week",
            "Are you comfortable working on-site three days a week?",
        ),
        (
            "do you live within commuting distance of austin",
            "Do you live within commuting distance of the office?",
        ),
        ("are you willing to relocate to austin", "Are you willing to relocate?"),
    ],
)
def test_a_saved_answer_must_itself_fit_the_family_and_place(
    saved: str, label: str, profile: Profile
) -> None:
    assert not reusable(remembered(saved), field(label), profile)


@pytest.mark.parametrize(
    ("saved", "label"),
    [
        ("are you willing to relocate to austin", "Would you be willing to relocate to Austin?"),
        ("please confirm you are willing to travel", "Are you willing to travel?"),
    ],
)
def test_the_same_family_and_place_in_other_words_is_reusable(
    saved: str, label: str, profile: Profile
) -> None:
    assert reuse_allowed(field(label), COMPANY, profile)
    assert reusable(remembered(saved), field(label), profile)


def test_the_wiring_must_check_both_the_field_and_the_saved_answer(profile: Profile) -> None:
    # A lone "Yes" box is a consent whatever the saved answer, so reusable() alone isn't enough.
    lone_box = field("Are you willing to travel?", "checkbox", ["Yes"])
    entry = remembered("are you willing to travel")

    assert reusable(entry, lone_box, profile)
    assert not reuse_allowed(lone_box, COMPANY, profile)


@pytest.mark.parametrize(
    ("saved", "label"),
    [
        ("are you willing to work in the office", "Are you willing to work hybrid?"),
        ("are you willing to work hybrid", "Are you willing to work on-site?"),
        ("are you willing to work hybrid in austin", "Can you work on-site in Austin?"),
        (
            "are you willing to work on site",
            "How many days a week are you willing to work on-site?",
        ),
    ],
)
def test_a_saved_answer_about_another_kind_of_office_work_is_not_reusable(
    saved: str, label: str, profile: Profile
) -> None:
    assert not reusable(remembered(saved), field(label), profile)


@pytest.mark.parametrize(
    ("saved", "label"),
    [
        ("are you willing to work in the office in austin", "Can you work on-site in Austin?"),
        ("are you willing to work in person", "Would you be comfortable working onsite?"),
        ("are you willing to work hybrid", "Would you be open to working hybrid?"),
    ],
)
def test_the_same_kind_of_office_work_in_other_words_is_reusable(
    saved: str, label: str, profile: Profile
) -> None:
    assert reusable(remembered(saved), field(label), profile)


def test_the_same_kind_of_office_work_somewhere_else_is_not_reusable(profile: Profile) -> None:
    entry = remembered("are you willing to work hybrid in austin")

    assert not reusable(entry, field("Are you willing to work hybrid in Boston?"), profile)


def verdicts(*pairs: tuple[int, str]) -> MeaningVerdicts:
    return MeaningVerdicts.model_validate(
        {"verdicts": [{"number": n, "same_as": i} for n, i in pairs]}
    )


def test_classify_wraps_the_wordings_as_untrusted_and_lists_each_ones_choices() -> None:
    asked = classify(
        [("would you be open to traveling for work", {"k1"})],
        {"k1": "are you willing to travel"},
    )

    assert asked.content.startswith("<untrusted")
    assert "k1: are you willing to travel" in asked.content
    assert "1. would you be open to traveling for work (k1 or none)" in asked.content
    assert "when in doubt" in asked.system.lower()


def test_classify_keeps_only_an_id_offered_for_that_wording() -> None:
    asked = classify(
        [("would you consider relocating", {"k1"}), ("can you travel for work", {"k2"})],
        {"k1": "are you willing to relocate", "k2": "are you willing to travel"},
    )

    assert asked.read(verdicts((1, "k1"), (2, "k1"))) == ["k1", None]
    assert asked.read(verdicts((1, "k7"), (2, "none"))) == [None, None]
    # A wording given two answers has none.
    assert asked.read(verdicts((1, "k1"), (1, "none"), (2, "k2"))) == [None, "k2"]
    assert asked.read(verdicts()) == [None, None]


def test_same_fit_needs_the_same_family_detail_and_numbers() -> None:
    assert same_fit("are you willing to travel", "would you be open to traveling for work")
    assert not same_fit("are you willing to travel", "are you willing to relocate")
    assert not same_fit("are you willing to work on site", "are you willing to work hybrid")
    assert not same_fit("are you willing to travel up to 25", "are you willing to travel up to 50")
    assert not same_fit("may we text you", "may we text you")


COMMUTING = [
    "Do you live within commuting distance of us?",
    "Do you live within commuting distance of Arlington, VA?",
    "Are you willing to commute to work?",
    "Are you willing to commute to campus?",
    "Are you willing to commute to downtown?",
    "Are you willing to commute to our Austin office?",
    "Do you live within a reasonable commuting distance of the office?",
    "Would you be able to commute to Austin?",
]


@pytest.mark.parametrize("label", COMMUTING)
def test_commuting_and_living_nearby_never_reuse(label: str, profile: Profile) -> None:
    # Each hinges on where that job is, so "Yes" for one employer says nothing about another.
    assert not reuse_allowed(field(label), COMPANY, profile)
    for saved in COMMUTING:
        assert not reusable(remembered(norm(saved)), field(label), profile)
        assert not same_fit(norm(saved), norm(label))


def test_the_prompt_counts_on_site_in_office_and_in_person_as_one_arrangement() -> None:
    system = classify([], {}).system

    assert "on site, in office and in person are one arrangement" in system
    assert "hybrid, on site, commuting, living nearby and days a week" in system


@pytest.mark.parametrize(
    ("kind", "options", "expected"),
    [("text", [], "LinkedIn"), ("select", ["Job Boards", "Referral"], "Job Boards")],
)
def test_a_reused_menu_path_types_only_its_last_step(
    kind: str, options: list[str], expected: str
) -> None:
    saved = BankAnswer(patterns=["How did you hear about us?"], answer="Job Boards > LinkedIn")
    result = _reused_answer(field("Where did you find this role?", kind, options), saved)
    assert result is not None
    assert result.value == expected
