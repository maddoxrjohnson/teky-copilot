from collections.abc import Sequence

from rapidfuzz import fuzz

from teky.apply.answers.questionnaire import BY_ID, STRICT_SCORE, current_patterns, strict_score
from teky.apply.form import FormField
from teky.apply.profile import BankAnswer
from teky.apply.sheet import DETERMINISTIC_CONFIDENCE, PATH, Answer, norm, pick_option

BANK_MIN_SCORE = 86
# The same words in much the same order and length too: a long question that only contains a
# saved one's words ("...how did you investigate the problem...") is a different question.
BANK_MIN_SHAPE = 50


def bank_answer(
    field: FormField, bank: Sequence[BankAnswer], company: str | None = None
) -> Answer | None:
    label = norm(field.label)
    scored: list[tuple[float, BankAnswer]] = []
    for entry in bank:
        if (question := BY_ID.get(entry.question or "")) is not None:
            score = strict_score(field.label, question.patterns, company)
            if score >= STRICT_SCORE:
                scored.append((score, entry))
            continue
        scored += [
            (fuzz.token_set_ratio(norm(pattern), label), entry)
            for pattern in entry.patterns
            if fuzz.token_sort_ratio(norm(pattern), label) >= BANK_MIN_SHAPE
        ]
    scored = [(score, entry) for score, entry in scored if score >= BANK_MIN_SCORE]
    if not scored or field.kind == "file":
        return None
    score, entry = max(scored, key=lambda pair: pair[0])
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
