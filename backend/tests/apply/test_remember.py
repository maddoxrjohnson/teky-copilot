import pytest

from teky.apply.answers import bank_answer
from teky.apply.answers.remember import (
    remember,
    remember_by_default,
    remember_field,
    unrememberable,
)
from teky.apply.form import FormField
from teky.apply.profile import BankAnswer

YES_NO = ["Yes", "No"]


def field(label: str, kind: str = "select", section: str | None = None) -> FormField:
    options = YES_NO if kind == "select" else []
    return FormField.model_validate(
        {"key": "#q", "label": label, "kind": kind, "options": options, "section": section}
    )


@pytest.mark.parametrize(
    ("saved", "asked"),
    [
        (
            "Do you have at least 2 years of professional experience with Python?",
            "Do you have at least 5 years of professional experience with Python?",
        ),
        (
            "Do you have an active Secret security clearance?",
            "Do you have an active Top Secret security clearance?",
        ),
        (
            "How many years of experience do you have with React?",
            "How many years of experience do you have with Go?",
        ),
        ("Are you at least 18 years of age?", "Are you at least 21 years of age?"),
        ("Do you have a valid driver's license?", "Do you not have a valid driver's license?"),
    ],
)
def test_a_remembered_answer_fills_only_its_own_wording(saved: str, asked: str) -> None:
    bank = remember([], saved, "Yes", "choice", "Acme")

    assert bank_answer(field(asked), bank, "Globex") is None
    same = bank_answer(field(f"1. {saved.upper()}"), bank, "Globex")
    assert same is not None
    assert same.value == "Yes"


@pytest.mark.parametrize(
    "asked",
    [
        field("Gender"),
        field("What is your sexual orientation?"),
        field("Do you identify as transgender?"),
        field("Do you identify as a member of the LGBTQ+ community?"),
        field("What are your pronouns?", kind="text"),
        field("Do you identify with any of these groups?", section="Voluntary Self-Identification"),
        field("Which of these describes you best?", section="Demographic survey"),
        field("Do you consider yourself part of a group?", section="Equal Employment Opportunity"),
        FormField(
            key="#q",
            label="Please check one of the boxes below:",
            kind="checkbox",
            options=["Yes, I have a disability", "No, I do not have a disability"],
        ),
        field("Upload your cover letter here", kind="file"),
        field("Have you ever worked at Acme Inc before?"),
        field("If yes, please explain", kind="text"),
        field("Please specify", kind="text"),
        field("If other, please provide details", kind="text"),
        field("#question_123", kind="text"),
        field("How did you hear about this job?", kind="text"),
        field("Where did you find this posting?"),
        field("Why do you want to work here?", kind="text"),
        field("Why are you interested in this role?", kind="text"),
        field("Have you previously applied to a position with us?"),
        field("What excites you about this opportunity?", kind="text"),
        field("How many years of C++ experience do you have?", kind="text"),
        field("How many years of C# experience do you have?", kind="text"),
    ],
    ids=lambda f: f.label,
)
def test_some_questions_are_never_remembered(asked: FormField) -> None:
    assert unrememberable(asked, "Acme Inc") is not None


def test_a_plain_question_can_be_remembered() -> None:
    assert unrememberable(field("Are you at least 18 years of age?"), "Acme Inc") is None


CONSENT_KEY = 'input[type=radio][name$="__systemfield_recording_consent"]'
CONSENT_OPTIONS = ["Yes, I consent to be recorded", "Opt out of recording"]
CONSENT_LABEL = "Interview Recording Consent"


def consent_field(label: str = CONSENT_LABEL, key: str = CONSENT_KEY) -> FormField:
    return FormField(key=key, label=label, kind="radio", required=True, options=CONSENT_OPTIONS)


def test_recording_consent_is_answered_only_from_its_saved_system_field() -> None:
    saved = BankAnswer(
        patterns=["interview recording consent"],
        answer="Opt out of recording",
        kind="choice",
        strict=True,
        field="_systemfield_recording_consent",
    )

    found = bank_answer(consent_field(), [saved], "Acme Inc")
    assert found is not None
    assert (found.value, found.source) == ("Opt out of recording", "answer_bank")
    # The key is what identifies it, so a reworded label still gets the answer.
    reworded = bank_answer(consent_field("Do you consent to interview recording?"), [saved])
    assert reworded is not None
    assert reworded.value == "Opt out of recording"
    assert bank_answer(consent_field(key="#q"), [saved]) is None
    # The same wording saved without the field never answers it.
    by_label = BankAnswer(
        patterns=["interview recording consent"], answer="Opt out of recording", strict=True
    )
    assert bank_answer(consent_field(), [by_label]) is None


def test_recording_consent_can_be_remembered_despite_its_short_label() -> None:
    assert unrememberable(consent_field(), "Acme Inc") is None
    assert unrememberable(consent_field(key="#q"), "Acme Inc") is not None


def saved_consent(answer: str) -> BankAnswer:
    return BankAnswer(
        patterns=["interview recording consent"],
        answer=answer,
        kind="choice",
        strict=True,
        field="_systemfield_recording_consent",
    )


def test_recording_consent_saved_answer_needs_an_exact_option() -> None:
    longer = FormField(
        key=CONSENT_KEY,
        label=CONSENT_LABEL,
        kind="radio",
        required=True,
        options=["Yes, I consent to be recorded and transcribed", "Opt out of recording"],
    )
    saved = saved_consent("Yes, I consent to be recorded")

    assert bank_answer(longer, [saved]) is None
    found = bank_answer(consent_field(), [saved_consent("yes i consent to be recorded")])
    assert found is not None
    assert found.value == CONSENT_OPTIONS[0]


def test_remember_field_replaces_a_saved_answer_this_form_cannot_take() -> None:
    path = "_systemfield_recording_consent"
    old = saved_consent("Opt out of recording")
    other_form = ["Yes, I consent", "No, I do not consent"]

    bank = remember_field(
        [old], path, CONSENT_LABEL, "No, I do not consent", replace=False, options=other_form
    )
    assert [e.answer for e in bank] == ["No, I do not consent"]

    kept = remember_field(
        [old], path, CONSENT_LABEL, CONSENT_OPTIONS[0], replace=False, options=CONSENT_OPTIONS
    )
    assert [e.answer for e in kept] == ["Opt out of recording"]


@pytest.mark.parametrize(
    "label",
    [
        "Do you have the right to work in the UK?",
        "Do you hold a valid work permit?",
        "Are you a permanent resident or green card holder?",
        "Will you require immigration support now or in the future?",
        "Will you need an H-1B now or in the future?",
        "Will you need H1B transfer?",
    ],
)
def test_work_rights_wordings_start_with_the_tick_off(label: str) -> None:
    assert not remember_by_default(field(label))


def test_an_everyday_question_starts_with_the_tick_on() -> None:
    assert remember_by_default(field("What is your notice period at your current job?"))
