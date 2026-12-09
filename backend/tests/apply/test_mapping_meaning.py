from collections.abc import Iterable

import pytest

from teky.apply.answers import DraftAnswer, DraftAnswers, map_answers
from teky.apply.answers.questionnaire import asked_wordings
from teky.apply.form import FieldKind, FormField
from teky.apply.profile import BankAnswer, Profile, ProfileEducation, WorkAuthorization
from teky.apply.sheet import Answer, AnswerSheet, FileRef, JobContext, Reused, Unanswered
from teky.llm.fake import FakeLLM

YES_NO = ["Yes", "No"]
JOB = JobContext(title="Software Engineer", company="Northwind Traders", description="")
SAVED_TRAVEL = "are you willing to travel up to 25 of the time"
TRAVEL = "Would you be able to travel up to 25% of the time?"
ASKED_TRAVEL = "would you be able to travel up to 25 of the time"

type Pair = tuple[str, str]


class FakeMeanings:
    """Agrees with every pair it's offered but those it's told to refuse, and keeps each batch."""

    def __init__(self, refuse: Iterable[Pair] = ()) -> None:
        self.refuse = set(refuse)
        self.asked: list[set[Pair]] = []

    async def same(self, pairs: Iterable[Pair]) -> set[Pair]:
        batch = set(pairs)
        self.asked.append(batch)
        return batch - self.refuse

    def offered(self) -> set[Pair]:
        return {pair for batch in self.asked for pair in batch}


def norm_label(label: str) -> str:
    return asked_wordings(label, JOB.company)[0]


def field(
    label: str, kind: FieldKind = "radio", options: list[str] | None = None, key: str = "#q"
) -> FormField:
    if options is None:
        options = YES_NO if kind in ("radio", "select") else []
    return FormField(key=key, label=label, kind=kind, options=options)


def saved(wording: str, answer: str = "Yes", **kw: object) -> BankAnswer:
    return BankAnswer.model_validate(
        {"patterns": [wording], "answer": answer, "kind": "choice", "strict": True, **kw}
    )


def with_bank(profile: Profile, *entries: BankAnswer) -> Profile:
    return profile.model_copy(update={"answer_bank": list(entries)})


async def test_a_reworded_question_takes_the_saved_answer(profile: Profile) -> None:
    meanings = FakeMeanings()

    sheet = await map_answers(
        [field(TRAVEL)], with_bank(profile, saved(SAVED_TRAVEL)), job=JOB, meanings=meanings
    )

    [reused] = sheet.answers
    assert (reused.value, reused.source, reused.confidence) == ("Yes", "answer_bank", 0.8)
    assert reused.rationale == f"means the same as your saved answer for {SAVED_TRAVEL!r}"
    assert reused.reused == Reused(wording=SAVED_TRAVEL, how="meaning")
    assert meanings.asked == [{(ASKED_TRAVEL, SAVED_TRAVEL)}]


async def test_reuse_needs_the_field_the_saved_answer_and_the_check_to_agree(
    profile: Profile,
) -> None:
    # (a) Fields the guards bar, though the check would agree: a lone box is a consent even when
    # the saved answer is reusable for it.
    barred = field("Can you travel up to 25% of the time for this role?", key="#barred")
    lone_box = field("Can you travel?", "checkbox", ["Yes"], key="#box")
    # (b) A saved answer about 50% isn't reusable for a 25% field.
    other = field("Is 25% travel acceptable to you?", key="#other")
    # (c) Allowed and reusable, but the check leaves it out.
    vetoed = field("Can you travel up to 25% of the time?", key="#vetoed")
    # (d) Consents and a question he answers each time never reach the check.
    consent = field("Do you consent to AI transcription of your interviews?", key="#consent")
    each_time = field("Are you comfortable working on-site three days a week?", key="#onsite")
    fields = [barred, other, vetoed, lone_box, consent, each_time]
    bank = [
        saved(SAVED_TRAVEL),
        saved("are you willing to travel up to 50 of the time for work"),
        saved("are you willing to travel"),
        saved("do you consent to ai transcription of your interviews"),
        saved("are you willing to work on site three days a week"),
    ]
    each_time_profile = profile.model_copy(
        update={"answer_bank": bank, "ask_each_time": ["onsite"]}
    )
    asked_vetoed = "can you travel up to 25 of the time"
    meanings = FakeMeanings(refuse=[(asked_vetoed, SAVED_TRAVEL)])
    drafts = DraftAnswers(
        answers=[
            DraftAnswer(field_key=f.key, value="No", confidence=0.6, rationale="drafted")
            for f in fields
        ]
    )
    llm = FakeLLM({"DraftAnswers": [drafts]})

    sheet = await map_answers(fields, each_time_profile, job=JOB, llm=llm, meanings=meanings)

    offered = meanings.offered()
    asked = {a for a, _ in offered}
    for kept in (barred, lone_box, consent, each_time):
        assert norm_label(kept.label) not in asked
    assert all(s != "are you willing to travel up to 50 of the time for work" for _, s in offered)
    assert (asked_vetoed, SAVED_TRAVEL) in offered
    assert len(meanings.asked) == 1
    by_key = {a.field_key: a for a in sheet.answers}
    assert by_key[other.key].reused is not None
    assert by_key[other.key].value == "Yes"
    for f in (barred, vetoed, lone_box, consent, each_time):
        assert f.key not in by_key or by_key[f.key].reused is None
    assert by_key[vetoed.key].source == "llm"


async def test_saved_answers_that_disagree_fill_nothing(profile: Profile) -> None:
    bank = with_bank(
        profile,
        saved(SAVED_TRAVEL, "Yes"),
        saved("can you travel up to 25 of the time", "No"),
    )

    # The check agreeing with only one of them mustn't pick the winner.
    meanings = FakeMeanings(refuse=[(ASKED_TRAVEL, "can you travel up to 25 of the time")])

    sheet = await map_answers([field(TRAVEL)], bank, job=JOB, meanings=meanings)

    assert sheet.answers == []
    assert [u.field_key for u in sheet.unanswered] == ["#q"]
    assert meanings.offered() == set()


async def test_a_yes_or_no_takes_only_an_option_spelled_the_same(profile: Profile) -> None:
    f = field(TRAVEL, options=["Yes, I can travel", "No"])

    sheet = await map_answers(
        [f], with_bank(profile, saved(SAVED_TRAVEL)), job=JOB, meanings=FakeMeanings()
    )

    assert sheet.answers == []


async def test_a_choice_is_reused_only_when_an_option_fits(profile: Profile) -> None:
    wording = "what is your preferred programming language"
    label = "Which programming language are you most comfortable coding in?"
    bank = with_bank(profile, saved(wording, "Python"))

    fits = await map_answers(
        [field(label, "select", ["Java", "Python", "Go"])], bank, job=JOB, meanings=FakeMeanings()
    )
    misses = await map_answers(
        [field(label, "select", ["Java", "Go", "Rust"])], bank, job=JOB, meanings=FakeMeanings()
    )

    assert [(a.value, a.reused is not None) for a in fits.answers] == [("Python", True)]
    assert misses.answers == []


async def test_a_text_field_takes_the_saved_text(profile: Profile) -> None:
    bank = with_bank(profile, saved("what is your notice period", "2 weeks"))

    sheet = await map_answers(
        [field("How much notice do you need to give?", "text")],
        bank,
        job=JOB,
        meanings=FakeMeanings(),
    )

    assert [a.value for a in sheet.answers] == ["2 weeks"]


async def test_without_meanings_nothing_is_reused(profile: Profile) -> None:
    sheet = await map_answers([field(TRAVEL)], with_bank(profile, saved(SAVED_TRAVEL)), job=JOB)

    assert sheet.answers == []
    assert sheet.unanswered == [Unanswered(field_key="#q", reason="no rule or saved answer fits")]


async def test_one_check_per_call_for_every_field(profile: Profile) -> None:
    meanings = FakeMeanings()
    bank = with_bank(profile, saved(SAVED_TRAVEL), saved("what is your notice period", "2 weeks"))
    fields = [
        field(TRAVEL, key="#travel"),
        field("How much notice do you need to give?", "text", key="#notice"),
    ]

    sheet = await map_answers(fields, bank, job=JOB, meanings=meanings)

    assert len(meanings.asked) == 1
    assert len(meanings.asked[0]) == 2
    assert [a.field_key for a in sheet.answers] == ["#travel", "#notice"]


def test_an_answer_saved_before_reuse_still_loads() -> None:
    old = Answer.model_validate(
        {"field_key": "#q", "value": "Yes", "source": "answer_bank", "confidence": 0.9}
    )
    new = old.model_copy(update={"reused": Reused(wording="are you a us citizen", how="meaning")})

    assert old.reused is None
    assert Answer.model_validate_json(new.model_dump_json()) == new


def reused_value(sheet: AnswerSheet) -> str | list[str] | FileRef | None:
    return next((a.value for a in sheet.answers if a.reused is not None), None)


@pytest.mark.parametrize(
    ("travel_ok", "answer", "reused"),
    [(False, "Yes", False), (False, "No", True), (True, "Yes", True), (True, "No", False)],
)
async def test_a_saved_travel_answer_must_agree_with_his_travel_setting(
    profile: Profile, travel_ok: bool, answer: str, reused: bool
) -> None:
    bank = with_bank(profile, saved(SAVED_TRAVEL, answer))

    sheet = await map_answers(
        [field(TRAVEL)], bank, job=JOB, meanings=FakeMeanings(), travel_ok=travel_ok
    )

    assert reused_value(sheet) == (answer if reused else None)


@pytest.mark.parametrize(
    ("willing", "answer", "reused"),
    [(False, "Yes", False), (False, "No", True), (True, "Yes", True)],
)
async def test_a_saved_relocation_answer_must_agree_with_his_profile(
    profile: Profile, willing: bool, answer: str, reused: bool
) -> None:
    mover = profile.model_copy(
        update={
            "willing_to_relocate": willing,
            "answer_bank": [saved("are you open to relocating", answer)],
        }
    )

    sheet = await map_answers(
        [field("Would you consider relocating?")], mover, job=JOB, meanings=FakeMeanings()
    )

    assert reused_value(sheet) == (answer if reused else None)


@pytest.mark.parametrize(
    ("onsite", "answer", "reused"), [("No", "Yes", False), ("Yes", "Yes", True)]
)
async def test_a_saved_onsite_answer_must_agree_with_his_own_onsite_answer(
    profile: Profile, onsite: str, answer: str, reused: bool
) -> None:
    bank = with_bank(
        profile,
        saved("onsite", onsite, kind="yes_no", question="onsite"),
        saved("are you willing to work in person", answer),
    )

    sheet = await map_answers(
        [field("Would you be comfortable working onsite?")], bank, job=JOB, meanings=FakeMeanings()
    )

    assert reused_value(sheet) == (answer if reused else None)


@pytest.mark.parametrize(("notice", "reused"), [("1 month", False), ("2 weeks", True)])
async def test_a_saved_notice_period_must_agree_with_his_own_answer(
    profile: Profile, notice: str, reused: bool
) -> None:
    bank = with_bank(
        profile,
        saved("notice", notice, kind="text", question="notice_period"),
        saved("what is your current notice period", "2 weeks"),
    )

    sheet = await map_answers(
        [field("How much notice do you need to give?", "text")],
        bank,
        job=JOB,
        meanings=FakeMeanings(),
    )

    assert reused_value(sheet) == ("2 weeks" if reused else None)


@pytest.mark.parametrize(
    ("citizen", "answer", "reused"),
    [(False, "Yes", False), (True, "Yes", True), (None, "Yes", True)],
)
async def test_a_saved_us_citizenship_answer_must_agree_with_his_profile(
    profile: Profile, citizen: bool | None, answer: str, reused: bool
) -> None:
    authorization = WorkAuthorization.model_validate(
        {**profile.work_authorization.model_dump(), "us_citizen": citizen}
    )
    person = profile.model_copy(
        update={
            "work_authorization": authorization,
            "answer_bank": [saved("are you a citizen of the united states", answer)],
        }
    )

    sheet = await map_answers(
        [field("Are you a United States citizen?")],
        person,
        job=JOB,
        meanings=FakeMeanings(),
    )

    assert reused_value(sheet) == (answer if reused else None)


async def test_an_education_level_is_reused_only_when_his_education_is_unknown(
    profile: Profile,
) -> None:
    label = "What is your level of education?"
    entry = saved("what is the highest level of education you have completed", "Master's degree")
    school = ProfileEducation.model_validate(
        {"school": "Example State University", "degree": "B.S. in Biology"}
    )
    known = profile.model_copy(update={"education": school, "answer_bank": [entry]})
    unknown = profile.model_copy(update={"education": None, "answer_bank": [entry]})

    contradicted = await map_answers(
        [field(label, "text")], known, job=JOB, meanings=FakeMeanings()
    )
    free = await map_answers([field(label, "text")], unknown, job=JOB, meanings=FakeMeanings())

    assert reused_value(contradicted) is None
    assert reused_value(free) == "Master's degree"


async def test_plain_travel_waits_for_his_travel_setting(profile: Profile) -> None:
    bank = with_bank(profile, saved("are you willing to travel for work"), saved(SAVED_TRAVEL))
    fields = [field("Can you travel for work?", key="#plain"), field(TRAVEL, key="#amount")]

    sheet = await map_answers(fields, bank, job=JOB, meanings=FakeMeanings())

    assert [a.field_key for a in sheet.answers if a.reused] == ["#amount"]


@pytest.mark.parametrize("travel_ok", [None, True])
async def test_travel_with_an_amount_only_in_its_help_text_is_not_reused(
    profile: Profile, travel_ok: bool | None
) -> None:
    f = FormField(
        key="#q",
        label="Are you willing to travel for work?",
        kind="radio",
        options=YES_NO,
        help_text="This role requires travel up to 50% of the time.",
    )
    bank = with_bank(profile, saved("can you travel for work"))

    sheet = await map_answers([f], bank, job=JOB, meanings=FakeMeanings(), travel_ok=travel_ok)

    assert reused_value(sheet) is None


async def test_plain_travel_is_reused_when_it_agrees_with_his_travel_setting(
    profile: Profile,
) -> None:
    bank = with_bank(profile, saved("are you willing to travel for work"))

    sheet = await map_answers(
        [field("Can you travel for work?")], bank, job=JOB, meanings=FakeMeanings(), travel_ok=True
    )

    assert reused_value(sheet) == "Yes"


async def test_an_american_citizen_answer_must_agree_with_his_profile(profile: Profile) -> None:
    authorization = WorkAuthorization.model_validate(
        {**profile.work_authorization.model_dump(), "us_citizen": False}
    )
    person = profile.model_copy(
        update={
            "work_authorization": authorization,
            "answer_bank": [saved("are you an american citizen or national")],
        }
    )

    sheet = await map_answers(
        [field("Are you an American citizen?")], person, job=JOB, meanings=FakeMeanings()
    )

    assert reused_value(sheet) is None
