import re
from collections.abc import Sequence

from rapidfuzz import fuzz

from teky.apply.answers.llm import is_essay
from teky.apply.answers.questionnaire import (
    BY_ID,
    STRICT_SCORE,
    asked_wordings,
    current_patterns,
    question_score,
)
from teky.apply.form import FormField
from teky.apply.profile import BankAnswer
from teky.apply.sheet import DETERMINISTIC_CONFIDENCE, PATH, Answer, norm, pick_option

BANK_MIN_SCORE = 86
# The same words in much the same order and length too: a long question that only contains a
# saved one's words ("...how did you investigate the problem...") is a different question.
BANK_MIN_SHAPE = 50
# Fewest words a saved wording needs to count as quoted inside a longer question.
BANK_MIN_QUOTED_WORDS = 3


def _quoted_in(pattern: str, label: str) -> bool:
    return len(pattern.split()) >= BANK_MIN_QUOTED_WORDS and bool(
        re.search(rf"(?<!\S){re.escape(pattern)}(?!\S)", label)
    )


def bank_answer(
    field: FormField, bank: Sequence[BankAnswer], company: str | None = None
) -> Answer | None:
    label = norm(field.label)
    scored: list[tuple[float, BankAnswer]] = []
    for entry in bank:
        # One remembered in review fills only its own wording: "at least 2 years" mustn't
        # answer "at least 5 years", which any score would let through.
        if entry.strict and entry.question is None:
            asked = asked_wordings(field.label, company)
            if any(norm(p) in asked for p in entry.patterns):
                scored.append((100, entry))
            continue
        if (question := BY_ID.get(entry.question or "")) is not None:
            score = question_score(field.label, question, company)
            if score >= STRICT_SCORE:
                scored.append((score, entry))
            continue
        # A short saved wording quoted whole inside a long question is the same question;
        # words merely scattered through it aren't. A yes/no is excluded (a qualifier flips
        # it), and so is an essay, which asks far more than the short saved answer.
        quotable = not is_essay(field) and not (
            entry.kind == "yes_no" or norm(entry.answer) in {"yes", "no"}
        )
        scored += [
            (fuzz.token_set_ratio(norm(pattern), label), entry)
            for pattern in entry.patterns
            if fuzz.token_sort_ratio(norm(pattern), label) >= BANK_MIN_SHAPE
            or (quotable and _quoted_in(norm(pattern), label))
        ]
    scored = [(score, entry) for score, entry in scored if score >= BANK_MIN_SCORE]
    if not scored or field.kind == "file":
        return None
    # Every quoted wording scores 100, so the closer whole-label match wins a tie.
    score, entry = max(
        scored,
        key=lambda pair: (
            pair[0],
            max(fuzz.token_sort_ratio(norm(p), label) for p in pair[1].patterns),
        ),
    )
    value: str | list[str] = entry.answer
    if field.is_choice:
        # "Job Boards > LinkedIn" for a menu whose choice opens another list.
        first, *rest = entry.answer.split(PATH)
        option = pick_option(field.options, [first])
        if option is None:
            return None
        value = [option] if field.kind == "checkbox" else PATH.join([option, *rest])
    return Answer(
        field_key=field.key,
        value=value,
        source="answer_bank",
        confidence=min(score / 100, DETERMINISTIC_CONFIDENCE),
        rationale=f"saved answer for {current_patterns(entry)[0]!r}",
    )
