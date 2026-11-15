import asyncio
from collections.abc import Sequence
from dataclasses import dataclass

from pydantic import Field

from teky.llm.base import LLM, LLMError
from teky.llm.untrusted import UNTRUSTED_NOTE, untrusted
from teky.resume.models import (
    Experience,
    Fact,
    MasterResume,
    Schema,
    TailoredBullet,
    plain_text,
)
from teky.resume.verify import Guard, answer_violations, judge_rewrites, squash_spaces

MAX_ANSWERS = 20
# All the answered questions and answers together, which bounds what one request costs.
MAX_ANSWERS_CHARS = 10000
MAX_QUESTION_CHARS = 500
MAX_ANSWER_CHARS = 2000
MAX_QUESTIONS = 6
MAX_BULLETS = 8


class RoleAnswer(Schema):
    question: str = Field(max_length=MAX_QUESTION_CHARS)
    answer: str = Field(max_length=MAX_ANSWER_CHARS)


class RoleQuestions(Schema):
    questions: list[str]


class RoleBullets(Schema):
    bullets: list[str]


@dataclass(frozen=True, slots=True)
class Dropped:
    text: str
    reason: str


@dataclass(frozen=True, slots=True)
class Proposal:
    bullets: list[str]
    dropped: list[Dropped]


QUESTIONS_SYSTEM = f"""\
You help a candidate fill out the resume entry for one role by asking them about it. The role \
and what its entry says so far are in the user message, with any questions already answered.

Ask 3 to 6 short questions, one thing each, that draw out what a strong resume bullet needs:
- projects they worked on, and what each was for
- systems or features they built or implemented, and their own part in the work
- the tools, languages and technologies they used
- results, with numbers where they have them: time or money saved, speed, scale, users, errors

When some questions are already answered, ask only follow-ups about what is still missing or \
vague, such as a result with no number or a project with no tools named. Never ask again \
something already answered, even in other words. Write each question plainly, to the candidate.

Ask open questions ("What did you use to build it?", "What changed once it shipped?"), never \
leading or yes/no ones. A question must not suggest a number, tool or outcome the candidate \
hasn't given: they will often just agree, and a bullet can only use what they said themselves.

{UNTRUSTED_NOTE}"""

BULLETS_SYSTEM = f"""\
You write resume bullets for one role from the candidate's own answers about it, which are in \
the user message along with the role.

Every bullet must be backed by the answers. A question is not a fact: only what the candidate \
said in an answer counts, and the role's existing entry is there for context only.
- Write only what the answers state. Add no number, metric, tool, technology, scope, team size \
or outcome they don't give, and keep every number exactly as they gave it.
- Don't upgrade ownership: "helped with" or "built" never becomes "led", "owned", \
"architected" or "managed".
- Past tense, starting with a strong verb, about one line each, plain text.
- One claim per bullet; don't repeat what the role's entry already says.

Return no bullets at all if the answers hold nothing usable.

{UNTRUSTED_NOTE}"""


def find_role(master: MasterResume, role_id: str) -> Experience | None:
    return next((role for role in master.experience if role.id == role_id), None)


def _role_details(role: Experience) -> str:
    lines = [f"{role.role} at {role.org}, {role.start} to {role.end}"]
    if role.location:
        lines.append(role.location)
    lines.append("What the entry says so far:")
    lines += [f"- {plain_text(fact.text)}" for fact in role.bullets]
    return "\n".join(lines)


def _answered(answers: Sequence[RoleAnswer]) -> list[RoleAnswer]:
    return [answer for answer in answers if answer.answer.strip()]


def _transcript(answers: Sequence[RoleAnswer]) -> str:
    return "\n\n".join(f"Q: {a.question.strip()}\nA: {a.answer.strip()}" for a in answers)


def _request(role: Experience, answers: Sequence[RoleAnswer], ask: str) -> str:
    parts = [untrusted(_role_details(role), source="resume role")]
    if answers:
        parts.append(untrusted(_transcript(answers), source="candidate answers"))
    parts.append(ask)
    return "\n\n".join(parts)


def _key(text: str) -> str:
    return squash_spaces(text).casefold()


async def ask_questions(
    llm: LLM, role: Experience, answers: Sequence[RoleAnswer], *, model: str
) -> list[str]:
    answered = _answered(answers)
    ask = "Ask your follow-up questions." if answered else "Ask your first questions."
    reply = await llm.structured(
        system=QUESTIONS_SYSTEM,
        messages=[{"role": "user", "content": _request(role, answered, ask)}],
        schema=RoleQuestions,
        model=model,
    )
    seen = {_key(answer.question) for answer in answered}
    questions: list[str] = []
    for question in reply.questions:
        # The client sends each question back with its answer, under the same cap.
        if len(question.strip()) > MAX_QUESTION_CHARS:
            continue
        if (key := _key(question)) and key not in seen:
            seen.add(key)
            questions.append(question.strip())
    if not questions and not answered:
        raise LLMError("the model asked no questions")
    return questions[:MAX_QUESTIONS]


async def propose_bullets(
    llm: LLM, master: MasterResume, role: Experience, answers: Sequence[RoleAnswer], *, model: str
) -> Proposal:
    answered = _answered(answers)
    if not answered:
        raise ValueError("propose_bullets needs at least one answer")
    reply = await llm.structured(
        system=BULLETS_SYSTEM,
        messages=[{"role": "user", "content": _request(role, answered, "Write the bullets.")}],
        schema=RoleBullets,
        model=model,
    )
    drafts: list[str] = []
    for raw in reply.bullets:
        text = squash_spaces(raw)
        if text and _key(text) not in {_key(draft) for draft in drafts}:
            drafts.append(text)
    drafted = [(f"draft.{i}", text) for i, text in enumerate(drafts[:MAX_BULLETS])]

    # The answers stand in for the fact a tailored rewrite is checked against.
    source = "\n".join(answer.answer.strip() for answer in answered)

    def check() -> dict[str, str]:
        guard = Guard(master)
        return {
            bullet_id: "; ".join(violation.detail for violation in found)
            for bullet_id, text in drafted
            if (found := answer_violations(guard, role, source, bullet_id, text))
        }

    # The guard's regexes are CPU work, kept off the event loop.
    reasons = await asyncio.to_thread(check)
    pending = [
        (Fact(id=bullet_id, text=source), TailoredBullet(fact_id=bullet_id, text=text))
        for bullet_id, text in drafted
        if bullet_id not in reasons
    ]
    # Raises on failure, so a bullet the judge never saw is never returned.
    for violation in await judge_rewrites(llm, pending, model=model):
        if violation.fact_id is not None:
            reasons[violation.fact_id] = violation.detail
    return Proposal(
        bullets=[text for bullet_id, text in drafted if bullet_id not in reasons],
        dropped=[Dropped(text, reasons[i]) for i, text in drafted if i in reasons],
    )
