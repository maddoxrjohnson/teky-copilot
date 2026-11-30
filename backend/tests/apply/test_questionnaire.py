from datetime import date

import pytest

from teky.apply.answers import answer_system, bank_answer, map_answers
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
from teky.apply.sheet import Answer, JobContext
from teky.llm.fake import FakeLLM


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
