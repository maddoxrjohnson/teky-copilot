import json
from pathlib import Path

import pytest

from teky.apply.answers import (
    CUT_MAX_CONFIDENCE,
    NEEDS_HUMAN,
    DraftAnswer,
    DraftAnswers,
    map_answers,
)
from teky.apply.answers.llm import answer_request
from teky.apply.escalation import Reason, decide
from teky.apply.form import FormField
from teky.apply.profile import Profile
from teky.apply.sheet import Documents, FileRef, JobContext
from teky.llm.base import LLMUnavailable
from teky.llm.fake import FakeLLM
from teky.resume.models import MasterResume
from tests.resume.canned import COMPANY, JOB_DESCRIPTION, JOB_TITLE

JOB = JobContext(title=JOB_TITLE, company=COMPANY, description=JOB_DESCRIPTION)
RESUME = Path("/tmp/resume.pdf")

FIRST = FormField(key="#first_name", label="First Name", kind="text", required=True)
RESUME_FIELD = FormField(key="#resume", label="Resume/CV", kind="file", required=True)
HEARD = FormField(
    key="#heard",
    label="How did you hear about this job?",
    kind="select",
    options=["Company careers page", "Referral"],
)
SUFFIX = FormField(
    key="#suffix", label="Suffix", kind="combobox", options=["Select One", "II", "Jr.", "Sr."]
)
WHY = FormField(key="#why", label="Why do you want to work at Lumen Freight?", kind="textarea")
KUBERNETES = FormField(
    key="#k8s",
    label="How many years of professional Kubernetes experience do you have?",
    kind="text",
    required=True,
)
TEAM = FormField(
    key="#team",
    label="Which team interests you most?",
    kind="radio",
    options=["Infrastructure", "Data Platform"],
    required=True,
)
LANGUAGES = FormField(
    key="#langs",
    label="Which languages have you used in production?",
    kind="checkbox",
    options=["Go", "Python", "Rust"],
)
CONSENT = FormField(
    key="#consent",
    label="I agree to the privacy notice.",
    kind="checkbox",
    options=["I agree to the privacy notice."],
    required=True,
)


def draft(key: str, value: str | list[str], confidence: float = 0.9) -> DraftAnswer:
    return DraftAnswer(field_key=key, value=value, confidence=confidence, rationale="because")


async def test_only_what_the_profile_and_bank_cant_answer_goes_to_the_llm(
    profile: Profile, master: MasterResume
) -> None:
    llm = FakeLLM()
    llm.add(
        DraftAnswers,
        DraftAnswers(
            answers=[
                draft(WHY.key, "I like freight.", 0.95),
                draft(KUBERNETES.key, NEEDS_HUMAN, 0.0),
                draft(TEAM.key, "Infrastructure", 0.8),
                draft(LANGUAGES.key, ["Go", "Python"], 0.9),
            ]
        ),
    )
    fields = [FIRST, RESUME_FIELD, HEARD, WHY, KUBERNETES, TEAM, LANGUAGES]

    sheet = await map_answers(
        fields,
        profile,
        master=master,
        documents=Documents(resume=RESUME),
        job=JOB,
        llm=llm,
        model="smart",
    )

    call = llm.calls_for(DraftAnswers)[0]
    assert call.model == "smart"
    form = call.messages[0]["content"].split("Questions:\n", 1)[1]
    assert form.startswith('<untrusted source="application form">')
    asked = json.loads(form.split("\n", 1)[1].removesuffix("\n</untrusted>"))
    assert [q["key"] for q in asked] == [WHY.key, KUBERNETES.key, TEAM.key, LANGUAGES.key]
    assert JOB_TITLE in call.messages[0]["content"]
    assert "exp.cobalt.1" in call.system
    assert "jordan.rivera@example.com" in call.system
    assert "eeo" not in call.system

    by_key = {a.field_key: a for a in sheet.answers}
    assert by_key[FIRST.key].source == "profile"
    assert by_key[RESUME_FIELD.key].value == FileRef(kind="resume", path=RESUME)
    assert by_key[HEARD.key].source == "answer_bank"
    assert by_key[TEAM.key].value == "Infrastructure"
    assert by_key[LANGUAGES.key].value == ["Go", "Python"]
    # Essays always get a human read, however sure the model is.
    assert (by_key[WHY.key].source, by_key[WHY.key].confidence) == ("llm", 0.6)
    assert [(u.field_key, u.reason) for u in sheet.unanswered] == [
        (KUBERNETES.key, "needs a human: because")
    ]


@pytest.mark.parametrize(
    ("field", "value", "reason"),
    [
        (TEAM, "Infra", "'Infra' is not one of the options"),
        (TEAM, ["Infrastructure", "Data Platform"], "expected one option"),
        (LANGUAGES, ["Go", "Java"], "is not one of the options"),
        (CONSENT, ["I agree to the privacy notice.", NEEDS_HUMAN], "needs a human"),
        (KUBERNETES, ["3"], "expected text"),
        (KUBERNETES, "  ", "expected text"),
        (SUFFIX, "Select One", "the model chose the placeholder"),
    ],
)
async def test_llm_answers_are_checked(
    profile: Profile,
    master: MasterResume,
    field: FormField,
    value: str | list[str],
    reason: str,
) -> None:
    llm = FakeLLM({"DraftAnswers": [DraftAnswers(answers=[draft(field.key, value)])]})
    sheet = await map_answers([field], profile, master=master, llm=llm, model="smart")
    assert sheet.answers == []
    assert reason in sheet.unanswered[0].reason


async def test_keys_the_model_skips_or_invents(profile: Profile, master: MasterResume) -> None:
    llm = FakeLLM(
        {"DraftAnswers": [DraftAnswers(answers=[draft("#made-up", "x"), draft(TEAM.key, "x")])]}
    )
    sheet = await map_answers([KUBERNETES], profile, master=master, llm=llm, model="smart")
    assert sheet.answers == []
    assert sheet.unanswered[0].reason == "the model gave no answer"


async def test_confidence_is_clamped(profile: Profile, master: MasterResume) -> None:
    llm = FakeLLM({"DraftAnswers": [DraftAnswers(answers=[draft(TEAM.key, "Infrastructure", 7)])]})
    sheet = await map_answers([TEAM], profile, master=master, llm=llm, model="smart")
    assert sheet.answers[0].confidence == 1.0


async def test_no_llm_call_when_nothing_is_left(profile: Profile, master: MasterResume) -> None:
    llm = FakeLLM()
    sheet = await map_answers([FIRST, HEARD], profile, master=master, llm=llm, model="smart")
    assert llm.calls == []
    assert len(sheet.answers) == 2


async def test_without_an_llm_the_rest_is_unanswered(
    profile: Profile, master: MasterResume
) -> None:
    sheet = await map_answers([FIRST, WHY], profile, master=master)
    assert [u.field_key for u in sheet.unanswered] == [WHY.key]


async def test_llm_failures_reach_the_caller(profile: Profile, master: MasterResume) -> None:
    llm = FakeLLM({"DraftAnswers": [LLMUnavailable("overloaded")]})
    with pytest.raises(LLMUnavailable):
        await map_answers([WHY], profile, master=master, llm=llm, model="smart")


async def test_code_spans_reach_neither_the_model_nor_the_form(
    profile: Profile, master: MasterResume
) -> None:
    job = master.experience[0]
    bullet = job.bullets[0].model_copy(update={"text": "Deployed on `git push` with Docker"})
    spanned = master.model_copy(
        update={
            "experience": [
                job.model_copy(update={"bullets": [bullet, *job.bullets[1:]]}),
                *master.experience[1:],
            ]
        }
    )
    llm = FakeLLM({"DraftAnswers": [DraftAnswers(answers=[draft(WHY.key, "I like `git push`.")])]})

    sheet = await map_answers([WHY], profile, master=spanned, llm=llm, model="smart", job=JOB)

    [call] = llm.calls
    assert "Deployed on git push with Docker" in call.system
    assert "`" not in call.system
    assert sheet.answers[0].value == "I like git push."


SHORT_BOX = FormField(
    key="#question_1",
    label="Describe your experience with Kubernetes.",
    kind="text",
    max_length=255,
)


@pytest.mark.parametrize(
    ("value", "reason"),
    [
        (
            "I run the deploy pipeline for a small freight team. " * 3
            + "The cluster work there is the closest match to this role. "
            + "I would like to learn more of the platform side here.",
            None,
        ),
        ("I " + "keep a cluster running " * 14 + "every day.", "the box takes 255"),
    ],
)
async def test_a_draft_too_long_for_the_box_is_cut_at_a_sentence(
    profile: Profile, master: MasterResume, value: str, reason: str | None
) -> None:
    assert len(value) > 255
    llm = FakeLLM({"DraftAnswers": [DraftAnswers(answers=[draft(SHORT_BOX.key, value)])]})
    sheet = await map_answers([SHORT_BOX], profile, master=master, llm=llm, model="smart")
    if reason:
        assert sheet.answers == []
        assert reason in sheet.unanswered[0].reason
        return
    cut = sheet.answers[0].value
    assert isinstance(cut, str)
    assert len(cut) <= 255
    assert cut.endswith(".")
    assert value.startswith(cut)
    assert cut != value
    assert "cut to fit the box's 255 characters" in (sheet.answers[0].rationale or "")


async def test_a_cut_skips_an_abbreviation_that_is_not_a_sentence_end(
    profile: Profile, master: MasterResume
) -> None:
    value = "I run clusters. " + "I use tools such as e.g. kubectl and helm " * 6 + "daily."
    assert value.index("e.g.") < 255 < len(value)
    llm = FakeLLM({"DraftAnswers": [DraftAnswers(answers=[draft(SHORT_BOX.key, value)])]})
    sheet = await map_answers([SHORT_BOX], profile, master=master, llm=llm, model="smart")
    assert sheet.answers[0].value == "I run clusters."


@pytest.mark.parametrize("abbreviation", ["U.S.", "Dr. Smith", "Acme Inc. Platform"])
async def test_a_cut_skips_an_abbreviation_before_a_capital(
    profile: Profile, master: MasterResume, abbreviation: str
) -> None:
    value = (
        "I run clusters. "
        + f"I ran the {abbreviation} Census cluster work with helm " * 6
        + "daily."
    )
    assert value.index(abbreviation) < 255 < len(value)
    llm = FakeLLM({"DraftAnswers": [DraftAnswers(answers=[draft(SHORT_BOX.key, value)])]})
    sheet = await map_answers([SHORT_BOX], profile, master=master, llm=llm, model="smart")
    assert sheet.answers[0].value == "I run clusters."


async def test_a_cut_answer_goes_to_review(profile: Profile, master: MasterResume) -> None:
    value = (
        "I have used OpenStack at work. "
        + "That was limited to reading dashboards and nothing more than that. " * 2
        + "I would like to learn the rest of the platform side with a team here. " * 2
    )
    assert len(value) > 255
    llm = FakeLLM({"DraftAnswers": [DraftAnswers(answers=[draft(SHORT_BOX.key, value)])]})
    sheet = await map_answers([SHORT_BOX], profile, master=master, llm=llm, model="smart")
    answer = sheet.answers[0]
    assert len(str(answer.value)) < len(value)
    assert answer.confidence <= CUT_MAX_CONFIDENCE
    verdict = decide([SHORT_BOX], sheet, min_confidence=0.75, fill_essay_drafts=True)
    assert verdict.reasons[0].reason == Reason.LOW_CONFIDENCE

    short = FormField(key="#years", label="Years of Kubernetes?", kind="text", max_length=255)
    llm = FakeLLM({"DraftAnswers": [DraftAnswers(answers=[draft(short.key, "Two years.")])]})
    sheet = await map_answers([short], profile, master=master, llm=llm, model="smart")
    assert sheet.answers[0].confidence == 0.9


def test_the_box_limit_reaches_the_model() -> None:
    assert '"max_length": 255' in answer_request([SHORT_BOX], None)


GITHUB = FormField(key="#GitHub", label="GitHub", kind="text")
OTHER = FormField(key="#Other", label="Other", kind="text")


async def test_an_optional_box_that_repeats_a_given_link_is_left_blank(
    profile: Profile, master: MasterResume
) -> None:
    github = profile.links.github
    assert github
    # Same link, spelled with a trailing slash and an upper-case host.
    repeat = github.replace("github.com", "GitHub.com") + "/"
    llm = FakeLLM({"DraftAnswers": [DraftAnswers(answers=[draft(OTHER.key, repeat, 0.6)])]})
    fields = [GITHUB, OTHER]
    sheet = await map_answers(fields, profile, master=master, llm=llm, model="smart")
    assert sheet.answer_for(OTHER.key) is None
    assert sheet.answer_for(GITHUB.key).value == github  # type: ignore[union-attr]
    assert "GitHub" in next(u.reason for u in sheet.unanswered if u.field_key == OTHER.key)
    assert decide(fields, sheet, min_confidence=0.7).reasons == []


async def test_an_optional_box_with_a_different_link_keeps_the_draft(
    profile: Profile, master: MasterResume
) -> None:
    llm = FakeLLM(
        {
            "DraftAnswers": [
                DraftAnswers(answers=[draft(OTHER.key, "https://other.example.org", 0.6)])
            ]
        }
    )
    sheet = await map_answers([GITHUB, OTHER], profile, master=master, llm=llm, model="smart")
    assert sheet.answer_for(OTHER.key) is not None


async def test_a_required_box_that_repeats_a_given_link_keeps_the_draft(
    profile: Profile, master: MasterResume
) -> None:
    github = profile.links.github
    assert github
    required = OTHER.model_copy(update={"required": True})
    llm = FakeLLM({"DraftAnswers": [DraftAnswers(answers=[draft(required.key, github, 0.6)])]})
    sheet = await map_answers([GITHUB, required], profile, master=master, llm=llm, model="smart")
    answer = sheet.answer_for(required.key)
    assert answer is not None
    assert answer.value == github
