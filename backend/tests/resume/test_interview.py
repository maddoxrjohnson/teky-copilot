import json
from collections.abc import Callable

import pytest

from teky.config import REPO_ROOT
from teky.llm.base import LLMError, LLMUnavailable
from teky.llm.fake import FakeLLM, LLMCall, Reply
from teky.resume.interview import (
    QUESTIONS_SYSTEM,
    RoleAnswer,
    RoleBullets,
    RoleQuestions,
    ask_questions,
    find_role,
    propose_bullets,
)
from teky.resume.models import Experience, MasterResume, load_master
from teky.resume.verify import RewriteVerdicts

MASTER = load_master(REPO_ROOT / "resume/example.yaml")

ANSWERS = [
    RoleAnswer(
        question="What did you build there?",
        answer="I built an internal dashboard in React that showed deploy status for my team.",
    ),
    RoleAnswer(
        question="Any results?", answer="People stopped asking in chat whether deploys were done."
    ),
]

SUPPORTED = "Built an internal React dashboard that showed deploy status for the team"


def cobalt(master: MasterResume = MASTER) -> Experience:
    role = find_role(master, "cobalt")
    assert role is not None
    return role


def judged(call: LLMCall) -> list[dict[str, str]]:
    items: list[dict[str, str]] = json.loads(call.messages[0]["content"])
    return items


def verdicts(
    *rejected: str, missing: tuple[str, ...] = ()
) -> Callable[[LLMCall], dict[str, object]]:
    def reply(call: LLMCall) -> dict[str, object]:
        return {
            "verdicts": [
                {
                    "fact_id": item["fact_id"],
                    "supported": item["fact_id"] not in rejected,
                    "problem": "ownership" if item["fact_id"] in rejected else "none",
                    "explanation": "compared with the answers",
                }
                for item in judged(call)
                if item["fact_id"] not in missing
            ]
        }

    return reply


def llm_with(*bullets: str, judge: Reply) -> FakeLLM:
    llm = FakeLLM()
    llm.add(RoleBullets, RoleBullets(bullets=list(bullets)))
    llm.add(RewriteVerdicts, judge)
    return llm


async def propose(llm: FakeLLM) -> tuple[list[str], dict[str, str]]:
    proposal = await propose_bullets(llm, MASTER, cobalt(), ANSWERS, model="smart")
    return proposal.bullets, {d.text: d.reason for d in proposal.dropped}


async def test_a_bullet_the_answers_support_is_kept() -> None:
    llm = llm_with(SUPPORTED, judge=verdicts())
    bullets, dropped = await propose(llm)
    assert bullets == [SUPPORTED]
    assert dropped == {}
    [call] = llm.calls_for(RewriteVerdicts)
    [item] = judged(call)
    assert item["rewrite"] == SUPPORTED
    assert "dashboard in React" in item["source_fact"]
    assert "What did you build" not in item["source_fact"]


@pytest.mark.parametrize(
    ("bullet", "reason"),
    [
        ("Built a React dashboard that cut deploy questions by 40%", "numbers not in your answers"),
        (
            "Built a React dashboard on Kubernetes showing deploy status",
            "terms not in your answers",
        ),
        ("Led the build of a React dashboard showing deploy status", "scope or ownership"),
        ("Built a dashboard", "characters; a bullet takes"),
    ],
)
async def test_a_bullet_claiming_more_than_the_answers_is_dropped_before_the_judge(
    bullet: str, reason: str
) -> None:
    llm = llm_with(SUPPORTED, bullet, judge=verdicts())
    bullets, dropped = await propose(llm)
    assert bullets == [SUPPORTED]
    assert reason in dropped[bullet]
    [call] = llm.calls_for(RewriteVerdicts)
    assert [item["rewrite"] for item in judged(call)] == [SUPPORTED]


async def test_a_term_from_the_role_entry_still_has_to_be_in_the_answers() -> None:
    # Go and Redis are in this role's own entry, but not in what the candidate said.
    bullet = "Built an internal dashboard in Go and Redis for deploy status"
    llm = llm_with(bullet, judge=verdicts())
    bullets, dropped = await propose(llm)
    assert bullets == []
    assert "Go" in dropped[bullet]
    assert not llm.calls_for(RewriteVerdicts)


async def test_a_bullet_the_judge_rejects_is_dropped() -> None:
    other = "Built a React dashboard so the team stopped asking about deploys in chat"
    llm = llm_with(SUPPORTED, other, judge=verdicts("draft.1"))
    bullets, dropped = await propose(llm)
    assert bullets == [SUPPORTED]
    assert dropped == {other: "ownership: compared with the answers"}


async def test_a_bullet_the_judge_gives_no_verdict_for_is_dropped() -> None:
    llm = llm_with(SUPPORTED, judge=verdicts(missing=("draft.0",)))
    bullets, dropped = await propose(llm)
    assert bullets == []
    assert dropped == {SUPPORTED: "the verifier gave no verdict"}


async def test_a_failed_judge_raises_rather_than_return_unjudged_bullets() -> None:
    llm = llm_with(SUPPORTED, judge=LLMUnavailable("down"))
    with pytest.raises(LLMUnavailable):
        await propose(llm)


async def test_repeated_and_blank_drafts_are_dropped_quietly() -> None:
    llm = llm_with(SUPPORTED, f"  {SUPPORTED.upper()} ", "  ", judge=verdicts())
    bullets, dropped = await propose(llm)
    assert bullets == [SUPPORTED]
    assert dropped == {}


async def test_no_usable_answers_means_no_bullets_asked_for() -> None:
    blank = [RoleAnswer(question="Anything else?", answer="   ")]
    with pytest.raises(ValueError, match="at least one answer"):
        await propose_bullets(FakeLLM(), MASTER, cobalt(), blank, model="smart")


async def test_the_bullets_prompt_fences_the_role_and_answers() -> None:
    llm = llm_with(SUPPORTED, judge=verdicts())
    await propose(llm)
    [call] = llm.calls_for(RoleBullets)
    content = call.messages[0]["content"]
    assert '<untrusted source="resume role">' in content
    assert '<untrusted source="candidate answers">' in content
    assert "dashboard in React" in content
    assert call.model == "smart"


async def test_first_questions_have_no_answers_to_follow_up_on() -> None:
    llm = FakeLLM({"RoleQuestions": [RoleQuestions(questions=["What did you build?"] * 2)]})
    questions = await ask_questions(llm, cobalt(), [], model="fast")
    assert questions == ["What did you build?"]
    [call] = llm.calls
    assert "Cobalt Labs" in call.messages[0]["content"]
    assert "candidate answers" not in call.messages[0]["content"]
    assert call.model == "fast"


async def test_follow_up_questions_see_the_answers_and_never_repeat_one() -> None:
    asked = [*(f"Question {i}?" for i in range(8)), " what did you  build there? "]
    llm = FakeLLM({"RoleQuestions": [RoleQuestions(questions=asked)]})
    questions = await ask_questions(llm, cobalt(), ANSWERS, model="fast")
    assert questions == [f"Question {i}?" for i in range(6)]
    content = llm.calls[0].messages[0]["content"]
    assert '<untrusted source="candidate answers">' in content
    assert "Q: What did you build there?\nA: I built an internal dashboard" in content


async def test_no_questions_at_all_is_an_error() -> None:
    llm = FakeLLM({"RoleQuestions": [RoleQuestions(questions=[])]})
    with pytest.raises(LLMError, match="no questions"):
        await ask_questions(llm, cobalt(), [], model="fast")


def test_only_experience_entries_are_roles() -> None:
    assert find_role(MASTER, "nope") is None
    assert all(find_role(MASTER, project.id) is None for project in MASTER.projects)


@pytest.mark.parametrize(
    ("answer", "bullet"),
    [
        (
            "I built a dashboard for the on-call rotation.",
            "Built a dashboard that reduced incidents significantly",
        ),
        (
            "My manager led the migration; I wrote the tests for it.",
            "Led the migration, cutting downtime for the release process",
        ),
        (
            "I started the cache layer but I did not finish it.",
            "Finished the cache layer, speeding up page loads for customers",
        ),
    ],
)
async def test_a_bullet_mostly_not_from_the_answers_is_dropped(answer: str, bullet: str) -> None:
    llm = llm_with(bullet, judge=verdicts())
    given = [RoleAnswer(question="What did you work on?", answer=answer)]
    proposal = await propose_bullets(llm, MASTER, cobalt(), given, model="smart")
    assert proposal.bullets == []
    [dropped] = proposal.dropped
    assert "of its words come from your answers" in dropped.reason


async def test_long_model_questions_are_left_out() -> None:
    long = "Tell me " + "more " * 120 + "?"
    llm = FakeLLM({"RoleQuestions": [RoleQuestions(questions=[long, "What did you build?"])]})
    assert await ask_questions(llm, cobalt(), [], model="fast") == ["What did you build?"]


def test_questions_prompt_asks_open_questions() -> None:
    assert "open questions" in QUESTIONS_SYSTEM
