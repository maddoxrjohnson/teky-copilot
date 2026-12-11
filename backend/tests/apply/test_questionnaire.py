from datetime import date

import pytest

from teky.apply.answers import DraftAnswer, DraftAnswers, answer_system, bank_answer, map_answers
from teky.apply.answers.former_employer import former_employer_answer
from teky.apply.answers.questionnaire import (
    BY_ID,
    QUESTIONS,
    STRICT_SCORE,
    YES_NO,
    asked_each_time,
    strict_score,
)
from teky.apply.form import FieldKind, FormField
from teky.apply.profile import BankAnswer, Profile, SalaryRange
from teky.apply.sheet import Answer, JobContext, Unanswered
from teky.llm.fake import FakeLLM
from teky.resume.models import Experience, Fact, MasterResume, Project


def field(label: str, kind: FieldKind = "radio", options: list[str] | None = None) -> FormField:
    return FormField(key=f"#{label[:20]}", label=label, kind=kind, options=options or [])


def saved(question: str, answer: str, patterns: list[str] | None = None) -> BankAnswer:
    return BankAnswer(
        patterns=patterns or list(BY_ID[question].patterns),
        answer=answer,
        kind="choice" if BY_ID[question].kind == "choice" else "text",
        question=question,
    )


def with_answers(profile: Profile, *entries: BankAnswer, **update: object) -> Profile:
    return profile.model_copy(update={"answer_bank": list(entries), **update})


async def mapped(profile: Profile, f: FormField, job: JobContext | None = None) -> object:
    sheet = await map_answers([f], profile, job=job)
    return (sheet.answers or sheet.unanswered)[0]


def test_question_ids_are_unique_and_choices_have_options() -> None:
    assert len(BY_ID) == len(QUESTIONS)
    assert all(q.options for q in QUESTIONS if q.kind == "choice")
    assert all(q.suggested in (None, *q.options) for q in QUESTIONS)


def job_at(company: str = "Acme", *platforms: str) -> JobContext:
    return JobContext(title="Engineer", company=company, description="", platforms=platforms)


# Wordings real forms used, with the company the job was at; none a saved pattern word for word.
@pytest.mark.parametrize(
    ("question", "company", "label"),
    [
        (
            "former_employee",
            "Affirm",
            "Have you previously been employed at Affirm for any length of time?",
        ),
        ("former_employee", "Booz Allen", "Have you previously been employed by Booz Allen?"),
        (
            "former_employee",
            "CrowdStrike, Inc.",
            "Do you now or have you previously worked for CrowdStrike, Inc. or any of its "
            "subsidiaries?",
        ),
        ("former_employee", "IBM", "Have you ever worked at IBM before?"),
        (
            "former_employee",
            "Acme",
            "Have you ever been employed by Acme in the past?",
        ),
        ("relatives", "Acme", "Are you a relative of a current Acme employee?"),
        ("relatives", "Acme", "Are you related to a current Acme employee?"),
        (
            "relatives",
            "Torc Robotics",
            "Do you have any relatives or family members currently employed at Torc Robotics?",
        ),
        (
            "relatives",
            "Accenture Federal Services",
            "Do you have any family members or people you have close relationships with who "
            "work for Accenture Federal Services?",
        ),
        ("onsite", "Acme", "Are you able to work from our US office three days per week?"),
        ("onsite", "Acme", "Are you able to work in the office three days per week?"),
        (
            "onsite",
            "Acme",
            "We're hybrid in our NYC and Boston offices. Are you able to commit to being in one "
            "of these offices 3 days per week?",
        ),
        (
            "clearance",
            "Acme",
            "Do you currently hold an active U.S. government security clearance?",
        ),
        ("clearance", "Acme", "Do you possess any type of Government Clearance?"),
        (
            "non_compete",
            "Acme",
            "Have you entered into any restrictive covenant, non-compete agreement, or "
            "non-disclosure agreement which could restrict you from performing any duties of any "
            "of the positions?",
        ),
        (
            "non_compete",
            "Acme",
            "Have you entered into a non-disclosure or non-compete agreement or understanding of "
            "any kind?",
        ),
        (
            "non_compete",
            "Acme",
            "6. Have you entered into a non-disclosure or non-compete agreement or understanding "
            "of any kind?",
        ),
        (
            "non_compete",
            "Acme",
            "Are you currently subject to any agreement (such as a non-compete, "
            "non-solicitation, non-disclosure, or similar restriction) that could limit your "
            "ability to perform this role?",
        ),
        (
            "non_compete",
            "Acme",
            "Are you currently subject to any restrictive covenants in an employment agreement "
            "or contract (i.e. non-competition, non-solicitation provisions)?",
        ),
        (
            "non_compete",
            "Acme",
            "Have you signed any non-compete agreement or customer non-solicit agreement with "
            "your current or former employer or any other agreement that might restrict you "
            "from performing the duties of this position?",
        ),
        (
            "non_compete",
            "Acme",
            "Are you subject to any employment restrictions, such as a non-compete agreement, "
            "or otherwise have restrictions on your ability to solicit customers from your "
            "current or former employer?",
        ),
        (
            "non_compete",
            "Acme",
            "Have you entered into an agreement (such as a non-competition or non-solicitation "
            "agreement) with your current employer, or any former employer or other party, "
            "that might restrict your ability to work for Acme?",
        ),
        (
            "non_compete",
            "Acme Corp",
            "Are you subject to a non-compete or other agreement, or aware of other "
            "circumstances, that would preclude or restrict your employment with Acme Corp?",
        ),
        (
            "non_compete",
            "Acme",
            "Are you subject to any continuing employment restrictions or obligations with your "
            "current or former employer? These restrictions (for example, non-competition or "
            "non-solicitation) may affect your ability to work for Acme.",
        ),
        ("conflict_of_interest", "Acme", "Conflict of interest"),
        ("conflict_of_interest", "Acme", "Do you have any conflicts of interest?"),
        ("conflict_of_interest", "Acme", "Do you have any potential conflicts of interest?"),
        (
            "disciplinary_action",
            "Acme",
            "Have you had, or do you expect, disciplinary action on a professional licence or "
            "certification?",
        ),
        (
            "disciplinary_action",
            "Acme",
            "Have you ever had disciplinary action taken against a professional license or "
            "certification?",
        ),
        (
            "non_compete",
            "WD",
            "Are you currently party to any employment, consulting or personal services "
            "agreement that (i) restricts your right to terminate such agreements or (ii) "
            "restricts your right to work for WD immediately upon hire?",
        ),
        (
            "military_support",
            "Shield AI",
            "Shield AI provides technology, services, and support to the United States military "
            "and allied forces with their various missions. Are there any reasons why you would "
            "not be able to fully contribute in support of the U.S. military and allied forces?",
        ),
    ],
)
async def test_a_saved_answer_fills_a_real_wording(
    profile: Profile, question: str, company: str, label: str
) -> None:
    answered = with_answers(profile, saved(question, "No"))
    result = await mapped(answered, field(label, "radio", list(YES_NO)), job_at(company))
    assert isinstance(result, Answer), result
    assert (result.value, result.source) == ("No", "answer_bank")


# Questions that share most of a saved question's words but ask something else.
@pytest.mark.parametrize(
    ("question", "label"),
    [
        ("clearance", "Do you currently hold an active TS/SCI security clearance with polygraph?"),
        ("clearance", "Do you hold a Top Secret security clearance?"),
        ("former_employee", "Have you previously worked for a government organization?"),
        ("former_employee", "Have you previously been employed by a federal contractor?"),
        ("former_employee", "Have you previously been employed by a competitor?"),
        ("former_employee", "Have you ever worked at a bank before?"),
        ("relatives", "Are you a relative of a former Acme employee?"),
        ("relatives", "Are you a relative of a current Acme client?"),
        ("relatives", "Are you related to a current employee of an Acme client?"),
        ("relatives", "Are you a relative of a current employee of an Acme vendor?"),
        ("former_employee", "Have you ever been employed by an Acme client in the past?"),
        ("former_employee", "Have you ever been employed by a supplier of Acme in the past?"),
        ("former_employee", "Have you ever been employed by any company in the past?"),
        (
            "onsite",
            "Are you able to work onsite in our Austin office 5 days a week and travel 50%?",
        ),
        ("onsite", "Are you able to commit to being on call one week per month?"),
        ("onsite", "Are you able to commit to working remotely full time?"),
        ("non_compete", "Are you willing to sign a non-compete agreement?"),
        (
            "non_compete",
            "Would you enter into a non-disclosure or non-compete agreement or understanding of "
            "any kind?",
        ),
        (
            "non_compete",
            "Will you enter into a non-disclosure or non-compete agreement or understanding of "
            "any kind?",
        ),
        (
            "non_compete",
            "Are you willing to be subject to any restrictive covenants in an employment "
            "agreement or contract (i.e. non-competition, non-solicitation provisions)?",
        ),
        (
            "non_compete",
            "Have you ever violated a non-disclosure or non-compete agreement or understanding "
            "of any kind?",
        ),
        (
            "non_compete",
            "Are you subject to a visa or other agreement, or aware of other circumstances, that "
            "would preclude or restrict your employment with Acme?",
        ),
        (
            "non_compete",
            "Are you subject to a background check or other agreement, or aware of other "
            "circumstances, that would preclude or restrict your employment with Acme?",
        ),
        (
            "non_compete",
            "Are you currently subject to any agreement (such as a non-compete, "
            "non-solicitation, non-disclosure, or similar restriction) that could limit your "
            "ability to relocate?",
        ),
        (
            "disciplinary_action",
            "Have you ever had disciplinary action taken against a professional license or "
            "certification, or been terminated?",
        ),
        (
            "conflict_of_interest",
            "Conflict of Interest: Do you currently hold a second job?",
        ),
        (
            "disciplinary_action",
            "Have you been convicted of a crime or had disciplinary action taken against a "
            "professional license?",
        ),
    ],
)
def test_a_saved_answer_leaves_a_different_question_alone(question: str, label: str) -> None:
    f = field(label, "radio", list(YES_NO))
    assert bank_answer(f, [saved(question, "Yes")], "Acme") is None


def test_a_hand_typed_answer_keeps_the_looser_match(profile: Profile) -> None:
    typed = BankAnswer(patterns=["Have you worked here before?"], answer="No", kind="yes_no")
    f = field("Have you worked here before? (any role)", "radio", list(YES_NO))
    result = bank_answer(f, [typed])
    assert result is not None
    assert result.value == "No"


async def test_a_saved_text_answer_fills_a_text_box(profile: Profile) -> None:
    answered = with_answers(profile, saved("alert_frequency", "7"))
    result = await mapped(
        answered, field("Select how often (in days) to receive an alert:", "text")
    )
    assert isinstance(result, Answer)
    assert result.value == "7"


class NoLLM:
    """Fails the test if the model is asked anything."""

    async def structured(self, *args: object, **kwargs: object) -> object:
        raise AssertionError("the model was asked")


async def test_ask_each_time_stops_on_the_question_without_the_model(profile: Profile) -> None:
    asked = with_answers(profile, ask_each_time=["former_employee"])
    label = "Have you previously been employed by Booz Allen?"
    sheet = await map_answers(
        [field(label, "radio", list(YES_NO))],
        asked,
        job=job_at("Booz Allen"),
        llm=NoLLM(),  # type: ignore[arg-type]
    )
    assert [u.reason for u in sheet.unanswered] == ["you asked to answer this yourself each time"]


async def test_ask_each_time_leaves_other_questions_to_the_rest(profile: Profile) -> None:
    asked = with_answers(profile, saved("clearance", "No"), ask_each_time=["former_employee"])
    label = "Do you hold a US Security Clearance?"
    result = await mapped(asked, field(label, "radio", list(YES_NO)), job_at())
    assert isinstance(result, Answer)


def test_the_model_is_not_told_which_questions_are_asked_each_time(profile: Profile) -> None:
    asked = with_answers(profile, ask_each_time=["former_employee"])
    assert "ask_each_time" not in answer_system(asked, None)
    assert "former_employee" not in answer_system(asked, None)


def test_the_model_is_not_told_other_names_of_a_school_off_the_resume(profile: Profile) -> None:
    stale = profile.model_copy(update={"school_other_names": {"Old Stale College": ["OSC"]}})
    assert "Old Stale College" not in answer_system(stale, None)
    assert "school_other_names" not in answer_system(stale, None)


def test_the_model_is_not_told_the_profile_salary_range(profile: Profile) -> None:
    paid = profile.model_copy(update={"salary_expectation": SalaryRange(min=91_000, max=97_000)})
    assert "97000" not in answer_system(paid, None)
    assert "desired or expected salary" in answer_system(paid, None)


async def test_a_pay_question_the_rules_leave_never_reaches_the_model(profile: Profile) -> None:
    llm = FakeLLM()
    fields = [
        field("Current salary", "text"),
        field("Salary", "text"),
        field("Desired salary", "select", ["$100k - $120k", "$120k+"]),
    ]
    sheet = await map_answers(fields, profile, job=job_at(), llm=llm)
    assert llm.calls == []
    assert not sheet.answers
    assert len(sheet.unanswered) == len(fields)


def test_saved_patterns_give_way_to_the_current_ones() -> None:
    stale = saved("former_employee", "No", patterns=["an old wording nobody uses"])
    f = field("Have you previously been employed by Booz Allen?", "radio", list(YES_NO))
    result = bank_answer(f, [stale], "Booz Allen")
    assert result is not None
    assert result.value == "No"


async def test_the_profile_questions_are_answered_by_the_rules(profile: Profile) -> None:
    answered = profile.model_copy(
        update={
            "answer_bank": [],
            "salary_expectation": SalaryRange(min=90_000, max=110_000),
            "willing_to_relocate": True,
            "earliest_start": date(2027, 1, 4),
        }
    )
    relocate = await mapped(answered, field("Are you willing to relocate?", "radio", ["Yes", "No"]))
    start = await mapped(answered, field("Earliest start date", "date"))
    salary = await mapped(answered, field("What are your salary expectations?", "text"))
    assert isinstance(relocate, Answer)
    assert relocate.value == "Yes"
    assert isinstance(start, Answer)
    assert start.value == "2027-01-04"
    assert isinstance(salary, Answer)
    assert salary.value == "$100,000 - $105,000"


SOURCES = ["Referral", "LinkedIn", "Company Website", "Career Fair", "Other"]


def job_from(*platforms: str) -> JobContext:
    return job_at("Acme", *platforms)


async def test_where_the_job_was_seen_beats_the_saved_how_found(profile: Profile) -> None:
    answered = with_answers(profile, saved("how_found", "Career Fair"))
    f = field("How did you hear about us?", "select", SOURCES)
    result = await mapped(answered, f, job_from("greenhouse"))
    assert isinstance(result, Answer)
    assert result.value == "Company Website"


async def test_the_saved_how_found_beats_the_linkedin_guess(profile: Profile) -> None:
    answered = with_answers(profile, saved("how_found", "Career Fair"))
    f = field("How did you hear about us?", "select", SOURCES)
    result = await mapped(answered, f, job_from())
    assert isinstance(result, Answer)
    assert result.value == "Career Fair"


async def test_the_saved_how_found_fills_a_text_box(profile: Profile) -> None:
    answered = with_answers(profile, saved("how_found", "A friend"))
    result = await mapped(answered, field("How did you hear about us?", "text"), job_from())
    assert isinstance(result, Answer)
    assert result.value == "A friend"


def test_onsite_question_matches_the_fully_onsite_commitment_wording() -> None:
    label = (
        "Given how quickly we\u2019re scaling and the level of collaboration this work requires, "
        "this role is fully onsite with the team. Are you willing to commit to this?"
    )
    assert strict_score(label, BY_ID["onsite"].patterns, None) >= STRICT_SCORE


@pytest.mark.parametrize("question", ["non_compete", "conflict_of_interest", "disciplinary_action"])
async def test_nothing_is_answered_without_a_saved_answer(profile: Profile, question: str) -> None:
    for pattern in BY_ID[question].patterns:
        f = field(pattern, "radio", list(YES_NO))
        result = await mapped(with_answers(profile), f, job_at("Acme"))
        assert not isinstance(result, Answer), pattern


NON_COMPETE = (
    "Have you entered into a non-disclosure or non-compete agreement or understanding of any kind?"
)


async def test_an_unsaved_question_stops_without_the_model(profile: Profile) -> None:
    sheet = await map_answers(
        [field(NON_COMPETE, "radio", list(YES_NO))],
        with_answers(profile),
        job=job_at(),
        llm=NoLLM(),  # type: ignore[arg-type]
    )
    assert sheet.answers == []
    assert "Your answers" in sheet.unanswered[0].reason


@pytest.mark.parametrize(
    "label",
    [
        "Are you party to any non-compete agreement with a current employer?",
        "Do you have a non-compete?",
    ],
)
async def test_a_reworded_non_compete_stops_without_the_model(profile: Profile, label: str) -> None:
    sheet = await map_answers(
        [field(label, "radio", list(YES_NO))],
        with_answers(profile),
        job=job_at(),
        llm=NoLLM(),  # type: ignore[arg-type]
    )
    assert sheet.answers == []
    assert "Your answers" in sheet.unanswered[0].reason


async def test_a_saved_non_compete_fills_without_the_model(profile: Profile) -> None:
    sheet = await map_answers(
        [field(NON_COMPETE, "radio", list(YES_NO))],
        with_answers(profile, saved("non_compete", "No")),
        job=job_at(),
        llm=NoLLM(),  # type: ignore[arg-type]
    )
    assert [(a.value, a.source) for a in sheet.answers] == [("No", "answer_bank")]


async def test_a_question_the_profile_answers_needs_no_saved_answer(profile: Profile) -> None:
    authorization = profile.work_authorization.model_copy(update={"clearance": "none"})
    sheet = await map_answers(
        [field("Do you hold a US Security Clearance?", "radio", list(YES_NO))],
        with_answers(profile, work_authorization=authorization),
        job=job_at(),
        llm=NoLLM(),  # type: ignore[arg-type]
    )
    assert [(a.value, a.source) for a in sheet.answers] == [("No", "profile")]


async def stopped(profile: Profile, f: FormField) -> str:
    sheet = await map_answers([f], profile, job=job_at(), llm=NoLLM())  # type: ignore[arg-type]
    assert sheet.answers == []
    return sheet.unanswered[0].reason


async def test_a_pattern_wording_with_nothing_saved_stops_without_the_model(
    profile: Profile,
) -> None:
    label = BY_ID["relatives"].patterns[0]
    reason = await stopped(with_answers(profile), field(label, "radio", list(YES_NO)))
    assert "Your answers" in reason


async def test_a_saved_non_compete_that_cant_fill_the_wording_stops(profile: Profile) -> None:
    answered = with_answers(profile, saved("non_compete", "No"))
    f = field("Do you have a non-compete?", "radio", list(YES_NO))
    assert "doesn't fit" in await stopped(answered, f)


async def test_a_saved_notice_period_that_fits_no_choice_stops(profile: Profile) -> None:
    answered = with_answers(profile, saved("notice_period", "2 weeks"))
    f = field("Notice period", "select", ["Immediately", "1-2 weeks", "1 month+"])
    assert "doesn't fit" in await stopped(answered, f)


async def test_a_held_clearance_still_goes_to_the_model(profile: Profile) -> None:
    authorization = profile.work_authorization.model_copy(update={"clearance": "secret"})
    f = field("Do you hold a US Security Clearance?", "radio", list(YES_NO))
    llm = FakeLLM({"DraftAnswers": [DraftAnswers(answers=[draft_yes(f.key)])]})
    sheet = await map_answers(
        [f], with_answers(profile, work_authorization=authorization), job=job_at(), llm=llm
    )
    assert [a.value for a in sheet.answers] == ["Yes"]


def draft_yes(key: str) -> DraftAnswer:
    return DraftAnswer(field_key=key, value="Yes", confidence=0.9, rationale="profile")


async def test_a_non_compete_in_the_help_text_stops(profile: Profile) -> None:
    f = FormField(
        key="#q1",
        label="Question 1",
        kind="radio",
        options=list(YES_NO),
        help_text="Are you bound by a non-compete agreement?",
    )
    assert "Your answers" in await stopped(with_answers(profile), f)


async def test_a_blocked_non_compete_wording_stops_plainly(profile: Profile) -> None:
    f = field("Would you be willing to sign a non-compete agreement?", "radio", list(YES_NO))
    assert await stopped(with_answers(profile), f) == "this is yours to answer"


def test_the_new_questions_bring_the_banner_back() -> None:
    assert BY_ID["conflict_of_interest"].added > BY_ID["clearance"].added
    assert BY_ID["disciplinary_action"].added > BY_ID["clearance"].added


FIRST_LEARN = "How did you first learn about this company as an employer?"


async def test_the_saved_how_found_fills_the_first_learn_wording(profile: Profile) -> None:
    answered = with_answers(profile, saved("how_found", "A friend"))
    result = await mapped(answered, field(FIRST_LEARN, "text"), job_from())
    assert isinstance(result, Answer)
    assert result.value == "A friend"


async def test_where_the_job_was_seen_beats_the_saved_first_learn_wording(
    profile: Profile,
) -> None:
    answered = with_answers(profile, saved("how_found", "Career Fair"))
    result = await mapped(answered, field(FIRST_LEARN, "select", SOURCES), job_from("greenhouse"))
    assert isinstance(result, Answer)
    assert result.value == "Company Website"


async def test_a_blocked_wording_is_not_taken_as_ask_each_time(profile: Profile) -> None:
    label = "Would you enter into a non-disclosure or non-compete agreement of any kind?"
    asked = profile.model_copy(update={"ask_each_time": ["non_compete"]})
    assert asked_each_time(label, asked, "Acme") is None


SMS_ASHBY = "It's ok to text me updates on my application."
SMS_SELECT = "I consent to receive SMS messages from Acme regarding my application"


@pytest.mark.parametrize(
    "label",
    [
        SMS_ASHBY,
        "It's OK to text me updates on my application",
        "Do you consent to receive text messages?",
        "Do you consent to receive SMS messages?",
        "I agree to receive text messages about my application",
        "Do you agree to receive text messages about your application?",
        "Can we text you about your application?",
        "Would you like to opt in to text messages?",
    ],
)
@pytest.mark.parametrize("kind", ["radio", "select"])
async def test_sms_opt_in_fills_a_saved_no(profile: Profile, label: str, kind: FieldKind) -> None:
    answered = with_answers(profile, saved("sms_opt_in", "No"))
    result = await mapped(answered, field(label, kind, list(YES_NO)), job_at())
    assert isinstance(result, Answer)
    assert result.value == "No"
    assert result.source == "answer_bank"


@pytest.mark.parametrize(
    "label",
    [
        "I'd rather not receive SMS updates",
        "Stop receiving text message updates?",
        "OK to contact you by phone or text message?",
        "Did you receive a text invitation from our recruiter?",
        "Do you agree to the SMS policy?",
        SMS_SELECT,
        "Do you not consent to receive text messages?",
        "Would you like to opt out of text messages?",
        "It's not ok to text me updates on my application.",
        "It isn't ok to text me updates on my application.",
        "Can we not text you about your application?",
        "Do you revoke consent to receive text messages?",
        "Do you deny consent to receive SMS messages?",
        "Do you agree to receive no text messages about your application?",
        "Do you decline consent to receive text messages?",
        "Do you reject consent to receive text messages?",
        "I agree to receive no SMS messages about my application",
        "Do you consent to receive no text messages?",
        "Would you like to opt in to no text messages?",
        "It isnt ok to text me updates on my application.",
        "Do you decline to receive text messages?",
        "Do you withdraw consent to receive SMS messages?",
    ],
)
async def test_sms_opt_in_strict_match_stops_other_wordings(profile: Profile, label: str) -> None:
    sheet = await map_answers(
        [field(label, "radio", list(YES_NO))],
        with_answers(profile, saved("sms_opt_in", "No")),
        job=job_at(),
        llm=NoLLM(),  # type: ignore[arg-type]
    )
    assert sheet.answers == []
    assert len(sheet.unanswered) == 1
    assert "can't answer" in sheet.unanswered[0].reason


@pytest.mark.parametrize(
    "label",
    [
        "I didn't agree to receive text messages about my application",
        "Wouldn't you like to opt in to text messages?",
        "I didnt agree to receive text messages about my application",
        "It wasnt ok to text me updates on my application.",
        "I didn\u2019t agree to receive text messages about my application",
    ],
)
async def test_sms_opt_in_stops_on_a_contracted_not(profile: Profile, label: str) -> None:
    sheet = await map_answers(
        [field(label, "radio", list(YES_NO))],
        with_answers(profile, saved("sms_opt_in", "No")),
        job=job_at(),
        llm=NoLLM(),  # type: ignore[arg-type]
    )
    assert sheet.answers == []
    assert len(sheet.unanswered) == 1
    assert "can't answer" in sheet.unanswered[0].reason


@pytest.mark.parametrize(
    "label",
    [
        "Do you opt-in to receive WhatsApp messages from Stripe recruiting?",
        "Do you opt-in to receive WhatsApp messages?",
    ],
)
@pytest.mark.parametrize("kind", ["radio", "select"])
async def test_sms_opt_in_fills_a_saved_no_on_whatsapp(
    profile: Profile, label: str, kind: FieldKind
) -> None:
    answered = with_answers(profile, saved("sms_opt_in", "No"))
    result = await mapped(answered, field(label, kind, list(YES_NO)), job_at("Stripe"))
    assert isinstance(result, Answer)
    assert result.value == "No"
    assert result.source == "answer_bank"


# The real Greenhouse label: a plain opt-in question, then the carrier's standard disclosure.
SMS_WHATSAPP_QUESTION = (
    "Would you like to receive communications via SMS and/or WhatsApp to the number provided "
    "on your application?"
)
SMS_WHATSAPP_DISCLOSURE = (
    f"{SMS_WHATSAPP_QUESTION} Message & data rates may apply and message frequency may vary. "
    "If you select no, we will only communicate with you via email and/or telephone calls. "
    "If you select yes and change your mind, you can always reply STOP to opt out."
)


@pytest.mark.parametrize("kind", ["radio", "select"])
@pytest.mark.parametrize("value", ["No", "Yes"])
async def test_sms_opt_in_fills_his_saved_answer_past_carrier_disclosure(
    profile: Profile, kind: FieldKind, value: str
) -> None:
    answered = with_answers(profile, saved("sms_opt_in", value))
    result = await mapped(answered, field(SMS_WHATSAPP_DISCLOSURE, kind, list(YES_NO)))
    assert isinstance(result, Answer)
    assert result.value == value
    assert result.source == "answer_bank"


# The real react-select shape: the scan sees a combobox, and the probe reads Yes and No from it.
async def test_sms_opt_in_fills_a_saved_no_on_a_react_select_combobox(profile: Profile) -> None:
    answered = with_answers(profile, saved("sms_opt_in", "No"))
    whatsapp = FormField(
        key="#question_1",
        label="Do you opt-in to receive WhatsApp messages from Acme Recruiting?",
        kind="combobox",
        options=list(YES_NO),
        help_text="Messages will only be sent regarding your candidacy with Acme.",
    )
    disclosure = field(SMS_WHATSAPP_DISCLOSURE, "combobox", list(YES_NO))
    for f in (whatsapp, disclosure):
        result = await mapped(answered, f, job_at("Acme"))
        assert isinstance(result, Answer)
        assert result.value == "No"
        assert result.source == "answer_bank"


# Its rows unread when scanned, it is filled only if opening it shows just Yes and No.
async def test_sms_opt_in_whatsapp_question_on_a_lazy_combobox_waits_to_check_its_rows(
    profile: Profile,
) -> None:
    result = await mapped(
        with_answers(profile, saved("sms_opt_in", "No")),
        field("Do you opt-in to receive WhatsApp messages from Acme Recruiting?", "combobox", []),
        job_at("Acme"),
    )
    assert isinstance(result, Answer)
    assert result.value == "No"
    assert result.exact_name
    assert result.only_among == ["Yes", "No"]


@pytest.mark.parametrize("options", [["Yes", "No", "Maybe"], ["Yes", "No, but email me"]])
async def test_sms_opt_in_combobox_without_plain_yes_no_still_stops(
    profile: Profile, options: list[str]
) -> None:
    result = await mapped(
        with_answers(profile, saved("sms_opt_in", "No")),
        field(
            "Do you opt-in to receive WhatsApp messages from Acme Recruiting?", "combobox", options
        ),
        job_at("Acme"),
    )
    assert isinstance(result, Unanswered)
    assert "can't answer" in result.reason


# The real Greenhouse react-select scans as a combobox, its rows unread until opened.
@pytest.mark.parametrize("options", [[], ["Yes", "No"]])
@pytest.mark.parametrize("value", ["No", "Yes"])
async def test_sms_opt_in_fills_his_saved_answer_on_a_lazy_combobox(
    profile: Profile, options: list[str], value: str
) -> None:
    answered = with_answers(profile, saved("sms_opt_in", value))
    result = await mapped(answered, field(SMS_WHATSAPP_DISCLOSURE + "*", "combobox", options))
    assert isinstance(result, Answer)
    assert result.value == value
    assert result.source == "answer_bank"
    assert result.exact_name
    # Unread rows are checked when the menu is opened to fill it.
    assert result.only_among == ([] if options else ["Yes", "No"])


async def test_sms_opt_in_combobox_with_other_choices_still_stops(profile: Profile) -> None:
    options = ["Yes", "No", "Only about this application"]
    answered = with_answers(profile, saved("sms_opt_in", "No"))
    result = await mapped(answered, field(SMS_WHATSAPP_DISCLOSURE, "combobox", options))
    assert not isinstance(result, Answer)
    assert "can't answer" in result.reason  # type: ignore[attr-defined]


@pytest.mark.parametrize("options", [[], ["Yes", "No"]])
async def test_sms_opt_in_lazy_combobox_without_saved_answer_asks_under_your_answers(
    profile: Profile, options: list[str]
) -> None:
    result = await mapped(profile, field(SMS_WHATSAPP_DISCLOSURE, "combobox", options))
    assert not isinstance(result, Answer)
    assert "answer it under Your answers" in result.reason  # type: ignore[attr-defined]


# His yes covers updates about his applications, not texts about other topics.
@pytest.mark.parametrize(
    "topic",
    [
        "about new roles",
        "and job alerts",
        "about other positions",
        "about new jobs",
        "about job openings",
        "about events",
        "about career opportunities",
        "and our newsletter",
    ],
)
async def test_sms_opt_in_saved_yes_stops_when_disclosure_question_adds_a_topic(
    profile: Profile, topic: str
) -> None:
    label = SMS_WHATSAPP_DISCLOSURE.replace(
        "receive communications via", f"receive communications {topic} via"
    )
    assert label != SMS_WHATSAPP_DISCLOSURE
    sheet = await map_answers(
        [field(label, "select", list(YES_NO))],
        with_answers(profile, saved("sms_opt_in", "Yes")),
        job=job_at(),
        llm=NoLLM(),  # type: ignore[arg-type]
    )
    assert sheet.answers == []
    assert len(sheet.unanswered) == 1
    assert "can't answer" in sheet.unanswered[0].reason


@pytest.mark.parametrize(
    "label",
    [
        f"{SMS_WHATSAPP_DISCLOSURE} We may also share your number with our partners.",
        f"{SMS_WHATSAPP_DISCLOSURE} Is this a mobile phone number?",
        "Would you like to stop receiving SMS and/or WhatsApp updates? "
        "Message & data rates may apply.",
        # A disclosure before the question doesn't count; only what follows one.
        "Reply STOP to opt out. Can we text you about your application?",
    ],
)
async def test_sms_opt_in_disclosure_with_extra_sentence_still_stops(
    profile: Profile, label: str
) -> None:
    sheet = await map_answers(
        [field(label, "radio", list(YES_NO))],
        with_answers(profile, saved("sms_opt_in", "No")),
        job=job_at(),
        llm=NoLLM(),  # type: ignore[arg-type]
    )
    assert sheet.answers == []
    assert len(sheet.unanswered) == 1
    assert "can't answer" in sheet.unanswered[0].reason


async def test_sms_opt_in_disclosure_without_saved_answer_asks_under_your_answers(
    profile: Profile,
) -> None:
    sheet = await map_answers(
        [field(SMS_WHATSAPP_DISCLOSURE, "select", list(YES_NO))],
        with_answers(profile),
        job=job_at(),
        llm=NoLLM(),  # type: ignore[arg-type]
    )
    assert sheet.answers == []
    assert len(sheet.unanswered) == 1
    assert "Your answers" in sheet.unanswered[0].reason


@pytest.mark.parametrize(
    "label",
    [
        "Do you not opt-in to receive WhatsApp messages?",
        "Don't you want to opt-in to receive WhatsApp messages?",
        "Would you like to opt out of WhatsApp messages?",
        "Can we contact you on WhatsApp at this phone number?",
    ],
)
async def test_sms_opt_in_whatsapp_negated_still_stops(profile: Profile, label: str) -> None:
    sheet = await map_answers(
        [field(label, "radio", list(YES_NO))],
        with_answers(profile, saved("sms_opt_in", "No")),
        job=job_at("Stripe"),
        llm=NoLLM(),  # type: ignore[arg-type]
    )
    assert sheet.answers == []
    assert len(sheet.unanswered) == 1
    assert "can't answer" in sheet.unanswered[0].reason


@pytest.mark.parametrize(
    "label",
    [
        "Do you opt-in to receive WhatsApp messages from Stripe's partners?",
        "Do you opt-in to receive WhatsApp messages from Stripe marketing?",
        "Do you opt-in to receive WhatsApp messages from our affiliates?",
        "Do you opt-in to receive promotional WhatsApp messages?",
        "Do you opt-in to receive WhatsApp messages from third parties?",
    ],
)
async def test_sms_opt_in_saved_yes_stops_on_partner_or_marketing_whatsapp(
    profile: Profile, label: str
) -> None:
    sheet = await map_answers(
        [field(label, "radio", list(YES_NO))],
        with_answers(profile, saved("sms_opt_in", "Yes")),
        job=job_at("Stripe"),
        llm=NoLLM(),  # type: ignore[arg-type]
    )
    assert sheet.answers == []
    assert len(sheet.unanswered) == 1
    assert "can't answer" in sheet.unanswered[0].reason


async def test_sms_opt_in_whatsapp_without_saved_answer_stops(profile: Profile) -> None:
    sheet = await map_answers(
        [
            field(
                "Do you opt-in to receive WhatsApp messages from Stripe recruiting?",
                "radio",
                list(YES_NO),
            )
        ],
        with_answers(profile),
        job=job_at("Stripe"),
        llm=NoLLM(),  # type: ignore[arg-type]
    )
    assert sheet.answers == []
    assert len(sheet.unanswered) == 1
    assert "Your answers" in sheet.unanswered[0].reason


async def test_sms_opt_in_needs_exact_yes_no_options(profile: Profile) -> None:
    sheet = await map_answers(
        [field(SMS_ASHBY, "radio", ["Yes", "No, but you may email me"])],
        with_answers(profile, saved("sms_opt_in", "No")),
        job=job_at(),
        llm=NoLLM(),  # type: ignore[arg-type]
    )
    assert sheet.answers == []
    assert len(sheet.unanswered) == 1


async def test_sms_opt_in_without_a_saved_answer_stops_without_the_model(
    profile: Profile,
) -> None:
    sheet = await map_answers(
        [field(SMS_ASHBY, "radio", list(YES_NO))],
        with_answers(profile),
        job=job_at(),
        llm=NoLLM(),  # type: ignore[arg-type]
    )
    assert sheet.answers == []
    assert len(sheet.unanswered) == 1
    assert "Your answers" in sheet.unanswered[0].reason


async def test_sms_opt_in_ask_each_time_keeps_its_reason(profile: Profile) -> None:
    asked = with_answers(profile, ask_each_time=["sms_opt_in"])
    sheet = await map_answers(
        [field(SMS_ASHBY, "radio", list(YES_NO))],
        asked,
        job=job_at(),
        llm=NoLLM(),  # type: ignore[arg-type]
    )
    assert [u.reason for u in sheet.unanswered] == ["you asked to answer this yourself each time"]


# The Workday WhatsApp checkbox, as captured in workday-source-already-chosen.
WORKDAY_WHATSAPP = (
    "WhatsApp Opt-in",
    "I accept the terms above, and would like to receive two-way conversational messages via "
    "WhatsApp.",
)


@pytest.mark.parametrize("answer", ["No", "Yes"])
@pytest.mark.parametrize(("label", "option"), [(SMS_ASHBY, SMS_ASHBY), WORKDAY_WHATSAPP])
async def test_sms_opt_in_lone_checkbox_is_never_ticked(
    profile: Profile, answer: str, label: str, option: str
) -> None:
    answered = with_answers(profile, saved("sms_opt_in", answer))
    sheet = await map_answers(
        [FormField(key="#opt", label=label, kind="checkbox", required=True, options=[option])],
        answered,
        job=job_at(),
        llm=NoLLM(),  # type: ignore[arg-type]
    )
    assert sheet.answers == []
    assert "can't answer" in sheet.unanswered[0].reason


async def test_sms_opt_in_leaves_contact_questions_alone(profile: Profile) -> None:
    answered = with_answers(profile, saved("sms_opt_in", "No"))
    phone = field("Best phone number to text you", "text")
    assert bank_answer(phone, answered.answer_bank) is None
    result = await mapped(answered, phone, job_at())
    assert isinstance(result, Answer)
    assert result.source != "answer_bank"
    check = field("Do you consent to a background check?", "radio", list(YES_NO))
    assert bank_answer(check, answered.answer_bank) is None


@pytest.mark.parametrize(
    "label",
    [
        "Would you like to opt out of text messages about your application?",
        "Do you want to opt out of SMS updates?",
        "I do not consent to receive text messages",
        "Is it ok to call or text you?",
        "Do you consent to Acme contacting you by phone, email, or text message about your"
        " application?",
        "Do you agree to our Terms of Service and SMS Terms?",
        "Can this phone number receive text messages?",
    ],
)
async def test_sms_opt_in_leaves_other_text_questions_to_him(profile: Profile, label: str) -> None:
    answered = with_answers(profile, saved("sms_opt_in", "No"))
    sheet = await map_answers(
        [field(label, "radio", list(YES_NO))],
        answered,
        job=job_at(),
        llm=NoLLM(),  # type: ignore[arg-type]
    )
    assert sheet.answers == []
    assert "can't answer" in sheet.unanswered[0].reason


@pytest.mark.parametrize(
    "label",
    [
        "Can we contact you about your application?",
        "Can we reach you about your application?",
        "I agree to receive messages about my application",
        "Do you agree to receive messages about your application?",
        "Do you consent to receive messages?",
        "Would you like to opt in to messages?",
        "It's ok to send me updates on my application.",
    ],
)
def test_sms_opt_in_needs_a_text_word(profile: Profile, label: str) -> None:
    f = field(label, "radio", list(YES_NO))
    answered = with_answers(profile, saved("sms_opt_in", "No"))
    assert bank_answer(f, answered.answer_bank, "Acme") is None
    asked = with_answers(profile, ask_each_time=["sms_opt_in"])
    assert asked_each_time(label, asked, "Acme") is None


@pytest.mark.parametrize("entries", [(), (saved("sms_opt_in", "No"),)])
async def test_sms_opt_in_other_options_stop_without_sending_him_to_your_answers(
    profile: Profile, entries: tuple[BankAnswer, ...]
) -> None:
    sheet = await map_answers(
        [field("Would you prefer updates by email or texts?", "select", ["Email", "Texts"])],
        with_answers(profile, *entries),
        job=job_at(),
        llm=NoLLM(),  # type: ignore[arg-type]
    )
    assert sheet.answers == []
    assert "can't answer" in sheet.unanswered[0].reason


def worked_at(master: MasterResume, *orgs: str, project: str | None = None) -> MasterResume:
    jobs = [
        Experience(
            id=f"job{i}",
            org=org,
            role="Analyst",
            start="Jun 2023",
            end="Aug 2024",
            bullets=[Fact(id=f"job{i}-1", text="Built reports.")],
        )
        for i, org in enumerate(orgs)
    ]
    projects = (
        [Project(id="p1", name=project, bullets=[Fact(id="p1-1", text="Wrote a parser.")])]
        if project
        else []
    )
    return master.model_copy(update={"experience": jobs, "projects": projects})


async def resume_mapped(
    profile: Profile,
    master: MasterResume | None,
    label: str,
    company: str = "Chartis",
    options: list[str] | None = None,
) -> Answer | Unanswered:
    sheet = await map_answers(
        [field(label, "radio", options or list(YES_NO))],
        profile,
        master=master,
        job=job_at(company),
        llm=NoLLM(),  # type: ignore[arg-type]
    )
    return (sheet.answers or sheet.unanswered)[0]


@pytest.mark.parametrize(
    "label",
    [
        "Have you ever been employed by Chartis in the past?",
        "Have you ever worked at this company before?",
        "Have you previously worked for Chartis?",
    ],
)
async def test_a_former_employer_question_is_no_when_the_resume_lacks_the_company(
    profile: Profile, master: MasterResume, label: str
) -> None:
    resume = worked_at(master, "Lumen Freight")
    result = await resume_mapped(with_answers(profile), resume, label)
    assert isinstance(result, Answer), result
    assert (result.value, result.source) == ("No", "resume")
    assert result.rationale == "Chartis isn't an employer on your resume"


@pytest.mark.parametrize(
    ("company", "org"),
    [
        ("Chartis", "The Chartis Group"),
        ("The Chartis Group", "Chartis, Inc."),
        ("Chartis", "chartis"),
    ],
)
async def test_a_former_employer_question_is_yes_when_the_resume_lists_the_company(
    profile: Profile, master: MasterResume, company: str, org: str
) -> None:
    resume = worked_at(master, "Lumen Freight", org)
    label = "Have you ever been employed by Chartis in the past?"
    result = await resume_mapped(with_answers(profile), resume, label, company)
    assert isinstance(result, Answer), result
    assert (result.value, result.source) == ("Yes", "resume")
    assert result.rationale == f"{org} is on your resume (Analyst, Jun 2023 to Aug 2024)"


async def test_the_resume_beats_a_saved_answer_for_every_company(
    profile: Profile, master: MasterResume
) -> None:
    answered = with_answers(profile, saved("former_employee", "No"))
    resume = worked_at(master, "The Chartis Group")
    label = "Have you ever been employed by Chartis in the past?"
    result = await resume_mapped(answered, resume, label)
    assert isinstance(result, Answer), result
    assert (result.value, result.source) == ("Yes", "resume")


async def test_a_former_employer_question_picks_worded_yes_no_options(
    profile: Profile, master: MasterResume
) -> None:
    label = "Have you ever been employed by Chartis in the past?"
    options = ["Yes, I have", "No, I have not"]
    resume = worked_at(master, "Lumen Freight")
    result = await resume_mapped(with_answers(profile), resume, label, options=options)
    assert isinstance(result, Answer), result
    assert result.value == "No, I have not"


async def test_a_project_named_like_the_company_is_not_an_employer(
    profile: Profile, master: MasterResume
) -> None:
    resume = worked_at(master, "Lumen Freight", project="Chartis")
    label = "Have you ever been employed by Chartis in the past?"
    result = await resume_mapped(with_answers(profile), resume, label)
    assert isinstance(result, Answer), result
    assert result.value == "No"


async def test_ask_each_time_still_stops_a_former_employer_question(
    profile: Profile, master: MasterResume
) -> None:
    asked = with_answers(profile, ask_each_time=["former_employee"])
    resume = worked_at(master, "The Chartis Group")
    label = "Have you ever been employed by Chartis in the past?"
    result = await resume_mapped(asked, resume, label, "The Chartis Group")
    assert isinstance(result, Unanswered)


async def test_without_resume_experience_a_former_employer_question_is_left_as_before(
    profile: Profile, master: MasterResume
) -> None:
    label = "Have you ever been employed by Chartis in the past?"
    for resume in (None, worked_at(master)):
        result = await resume_mapped(with_answers(profile), resume, label)
        assert isinstance(result, Unanswered), result


@pytest.mark.parametrize(
    "label",
    [
        "Have you ever been employed by a Chartis competitor?",
        "Have you ever been employed by a Chartis client in the past?",
        "Have you ever been employed by a customer of Chartis?",
        "Do you have relatives who have been employed by Chartis?",
        "Do you know anyone who has worked at Chartis?",
        "Are you eligible for rehire at Chartis?",
        "Have you ever been employed by Chartis in the past? If so, are you eligible for rehire?",
        "Have you ever been employed by Northwind in the past?",
        "Have you ever been employed by any company in the past?",
    ],
)
def test_other_employment_questions_are_not_answered_from_the_resume(
    profile: Profile, master: MasterResume, label: str
) -> None:
    resume = worked_at(master, "Chartis", "Northwind")
    f = field(label, "radio", list(YES_NO))
    assert former_employer_answer(f, with_answers(profile), resume, "Chartis") is None


_WORKED_THERE_RULE = "plain question whether they have ever or previously"


@pytest.mark.parametrize(
    "label",
    [
        "Are you a former employee of Chartis?",
        "Were you ever employed by this company?",
        "Have you worked for us before?",
        "Have you worked here before?",
        "Have you ever been employed by this company? If yes, please list your dates",
    ],
)
async def test_ask_each_time_keeps_the_model_off_former_employer_questions(
    profile: Profile, master: MasterResume, label: str
) -> None:
    asked = with_answers(profile, ask_each_time=["former_employee"])
    f = field(label, "radio", list(YES_NO))
    llm = FakeLLM({"DraftAnswers": [DraftAnswers(answers=[])]})
    await map_answers(
        [f], asked, master=worked_at(master, "Lumen Freight"), job=job_at("Chartis"), llm=llm
    )
    for call in llm.calls:
        assert "having worked for the company before" in call.system
        assert _WORKED_THERE_RULE not in call.system


def test_the_model_answers_only_plain_former_employer_questions_from_the_resume(
    profile: Profile, master: MasterResume
) -> None:
    system = answer_system(with_answers(profile), worked_at(master, "Lumen Freight"))
    assert _WORKED_THERE_RULE in system
    for left in ("currently", "subsidiaries", "contractor", "intern", "last 5 years"):
        assert left in system
    for resume in (None, worked_at(master)):
        assert _WORKED_THERE_RULE not in answer_system(with_answers(profile), resume)


@pytest.mark.parametrize(
    ("org", "company"),
    [
        ("Capital One", "Capital Group"),
        ("Apex Systems", "Apex Group"),
        ("Delta Dental", "Delta"),
        ("Apple", "Apple Leisure Group"),
        ("Insight", "Insight Global"),
        ("Booz Allen Hamilton", "Hamilton"),
        ("J.P. Morgan", "JPMorgan Chase & Co."),
    ],
)
async def test_a_resume_employer_only_like_the_company_is_never_a_yes(
    profile: Profile, master: MasterResume, org: str, company: str
) -> None:
    label = "Have you ever been employed by this company in the past?"
    result = await resume_mapped(with_answers(profile), worked_at(master, org), label, company)
    assert isinstance(result, Unanswered), result
    assert f"your resume lists {org}" in result.reason


async def test_differently_spaced_names_are_the_same_company(
    profile: Profile, master: MasterResume
) -> None:
    label = "Have you ever been employed by this company in the past?"
    result = await resume_mapped(
        with_answers(profile), worked_at(master, "J.P. Morgan"), label, "JPMorgan"
    )
    assert isinstance(result, Answer), result
    assert result.value == "Yes"


@pytest.mark.parametrize(
    "label",
    [
        "Have you ever been employed by Chartis or any of its subsidiaries?",
        "Have you ever been employed by Chartis or any of its affiliates?",
    ],
)
async def test_a_subsidiaries_question_is_yes_or_a_stop_never_no(
    profile: Profile, master: MasterResume, label: str
) -> None:
    stopped = await resume_mapped(with_answers(profile), worked_at(master, "Lumen Freight"), label)
    assert isinstance(stopped, Unanswered), stopped
    worked = await resume_mapped(with_answers(profile), worked_at(master, "Chartis"), label)
    assert isinstance(worked, Answer), worked
    assert worked.value == "Yes"


@pytest.mark.parametrize(
    "label",
    [
        "Have you ever been employed by Chartis in the last 5 years?",
        "Have you been employed by Chartis in the past 12 months?",
        "Have you been employed by Chartis within the past two years?",
        "Have you been employed by this company in the past 5 yrs?",
    ],
)
def test_a_former_employer_question_with_a_time_window_stops(
    profile: Profile, master: MasterResume, label: str
) -> None:
    f = field(label, "radio", list(YES_NO))
    result = former_employer_answer(
        f, with_answers(profile), worked_at(master, "Lumen Freight"), "Chartis"
    )
    assert isinstance(result, Unanswered), result


def test_the_former_employee_hint_says_the_resume_decides() -> None:
    assert "resume" in (BY_ID["former_employee"].hint or "")
