import re
from collections.abc import Sequence

from rapidfuzz import fuzz

from teky.apply.answers.llm import is_essay
from teky.apply.answers.questionnaire import (
    BY_ID,
    STRICT_SCORE,
    YES_NO,
    asked_wordings,
    current_patterns,
    question_score,
)
from teky.apply.answers.system_fields import system_field
from teky.apply.form import FormField
from teky.apply.profile import BankAnswer
from teky.apply.sheet import (
    DETERMINISTIC_CONFIDENCE,
    PATH,
    Answer,
    chosen_value,
    equal_option,
    norm,
    pick_option,
    plain_answer,
)

BANK_MIN_SCORE = 86
# The same words in much the same order and length too: a long question that only contains a
# saved one's words ("...how did you investigate the problem...") is a different question.
BANK_MIN_SHAPE = 50
# Fewest words a saved wording needs to count as quoted inside a longer question.
BANK_MIN_QUOTED_WORDS = 3
# Near a saved wording's words these turn the question around ("other than your preferred
# language", "preferred language, excluding Python").
QUOTE_QUALIFIERS = (
    "other than",
    "besides",
    "except",
    "apart from",
    "aside from",
    "instead of",
    "excluding",
)
# Right before a saved wording's words these ask for another one ("second preferred language").
ORDINAL_QUALIFIERS = frozenset(
    {"second", "secondary", "next", "alternate", "alternative", "backup"}
)
# Too common to anchor a qualifier window ("for", "your").
FILLER_WORDS = frozenset(
    {"your", "you", "the", "a", "an", "of", "for", "to", "in", "is", "what", "do", "which"}
)
# "not" flips the question only right before the wording; "Are you not sure? Preferred language"
# doesn't.
_NOT_BEFORE = re.compile(
    r"(?<!\S)(?:not|isn t|don t)(?: have)?(?: (?:your|their|our|his|her|the|a|an|my))?(?: most)?$"
)
_QUALIFIER_REACH = 3
_LEAST_REACH = 2


def _quoted_in(pattern: str, label: str) -> bool:
    return len(pattern.split()) >= BANK_MIN_QUOTED_WORDS and bool(
        re.search(rf"(?<!\S){re.escape(pattern)}(?!\S)", label)
    )


def _phrase_near(tokens: list[str], marked: list[bool], words: set[str]) -> bool:
    first = marked.index(True)
    for phrase in QUOTE_QUALIFIERS:
        parts = phrase.split()
        if all(part in words for part in parts):
            continue
        for start in range(len(tokens) - len(parts) + 1):
            if tokens[start : start + len(parts)] != parts:
                continue
            end = start + len(parts)
            # In front of the wording a qualifier clause can run long ("Other than Python or
            # Java, what is your preferred..."); after it only the next few words count.
            if end <= first:
                return True
            near = [
                *range(max(0, start - _QUALIFIER_REACH), start),
                *range(end, end + _QUALIFIER_REACH),
            ]
            if any(i < len(tokens) and marked[i] for i in near):
                return True
    return False


def _leading_qualifier(tokens: list[str], marked: list[bool], words: set[str]) -> bool:
    for i, token in enumerate(tokens):
        if token in words:
            continue
        # "Second most preferred" asks for another one too.
        if token in ORDINAL_QUALIFIERS and (
            (i + 1 < len(tokens) and marked[i + 1])
            or (i + 2 < len(tokens) and tokens[i + 1] == "most" and marked[i + 2])
        ):
            return True
        # "At least 3 days a week" isn't a "least preferred".
        at_least = i > 0 and tokens[i - 1] == "at"
        if token == "least" and not at_least and any(marked[i + 1 : i + 1 + _LEAST_REACH]):
            return True
    return False


def _qualified(pattern: str, label: str) -> bool:
    """Whether a qualifier sits next to the label's words that are the saved wording's, wherever
    they fall, so a reordered or suffixed label can't slip past a check for a verbatim copy."""
    words = set(pattern.split())
    tokens = label.split()
    marked = [t in words and t not in FILLER_WORDS for t in tokens]
    if not any(marked):
        return False
    if _phrase_near(tokens, marked, words) or _leading_qualifier(tokens, marked, words):
        return True
    # "not" counts only in front of a run of the wording's words.
    return any(
        _NOT_BEFORE.search(" ".join(tokens[:i]))
        for i, is_marked in enumerate(marked)
        if is_marked and (i == 0 or not marked[i - 1])
    )


def _best_shape(entry: BankAnswer, label: str) -> float:
    return max(fuzz.token_sort_ratio(norm(p), label) for p in entry.patterns)


def _system_field_answer(field: FormField, bank: Sequence[BankAnswer], path: str) -> Answer | None:
    entry = next((e for e in bank if e.field == path), None)
    option = equal_option(field.options, [entry.answer]) if entry else None
    if option is None:
        return None
    return Answer(
        field_key=field.key,
        value=option,
        source="answer_bank",
        confidence=DETERMINISTIC_CONFIDENCE,
        rationale="your saved answer for this Ashby system field",
    )


def yes_no_pair(field: FormField) -> bool:
    """A single pick between exactly Yes and No, as the form spells them. A combobox whose rows
    haven't been read (a lazy menu) counts: at fill time it is opened and filled only if Yes and
    No are its only rows."""
    if field.kind == "combobox" and not field.options:
        return True
    return (
        field.kind in {"radio", "select", "combobox"}
        and len(field.options) == 2
        and all(equal_option(field.options, [name]) for name in ("Yes", "No"))
    )


def _choice_only(entry: BankAnswer) -> bool:
    question = BY_ID.get(entry.question or "")
    return question is not None and question.choice_only


def _pick(field: FormField, entry: BankAnswer, name: str) -> str | None:
    if _choice_only(entry):
        # A lazy combobox has no rows to match against yet; only Yes or No itself is carried
        # over, and filling checks the opened menu offers nothing else.
        return equal_option(field.options or list(YES_NO), [name])
    return pick_option(field.options, [name])


def _pick_path(field: FormField, entry: BankAnswer, first: str, rest: list[str]) -> str | None:
    option = _pick(field, entry, first)
    if option is None and rest and field.kind != "combobox":
        # A fixed list can name just the last step ("LinkedIn") with no "Job Boards" above it.
        option = _pick(field, entry, rest[-1])
    return option


def bank_answer(
    field: FormField, bank: Sequence[BankAnswer], company: str | None = None
) -> Answer | None:
    if (path := system_field(field)) is not None:
        return _system_field_answer(field, bank, path)
    label = norm(field.label)
    scored: list[tuple[float, float, BankAnswer]] = []
    # An entry saved for a system field answers that field only, whatever its wording.
    for entry in (e for e in bank if e.field is None):
        # One remembered in review fills only its own wording: "at least 2 years" mustn't
        # answer "at least 5 years", which any score would let through.
        if entry.strict and entry.question is None:
            asked = asked_wordings(field.label, company)
            if any(norm(p) in asked for p in entry.patterns):
                scored.append((100, _best_shape(entry, label), entry))
            continue
        if (question := BY_ID.get(entry.question or "")) is not None:
            score = question_score(field.label, question, company)
            if score >= STRICT_SCORE and (not question.choice_only or yes_no_pair(field)):
                scored.append((score, _best_shape(entry, label), entry))
            continue
        # A short saved wording quoted whole inside a long question is the same question;
        # words merely scattered through it aren't. A yes/no is excluded (a qualifier flips
        # it), and so is an essay, which asks far more than the short saved answer.
        quotable = not is_essay(field) and not (
            entry.kind == "yes_no" or norm(entry.answer) in {"yes", "no"}
        )
        # Any saved wording qualified in the label blocks the whole entry, not just that wording.
        if any(_qualified(norm(p), label) for p in entry.patterns):
            continue
        for pattern in entry.patterns:
            shape = fuzz.token_sort_ratio(norm(pattern), label)
            if shape >= BANK_MIN_SHAPE or (quotable and _quoted_in(norm(pattern), label)):
                scored.append((fuzz.token_set_ratio(norm(pattern), label), shape, entry))
    scored = [item for item in scored if item[0] >= BANK_MIN_SCORE]
    if not scored or field.kind == "file":
        return None
    # Every quoted wording scores 100, so the closer whole-label match wins a tie.
    score, _, entry = max(scored, key=lambda item: item[:2])
    value: str | list[str] = plain_answer(field.kind, entry.answer)
    exact = False
    if field.is_choice or (_choice_only(entry) and field.kind == "combobox"):
        # "Job Boards > LinkedIn" for a menu whose choice opens another list.
        first, *rest = entry.answer.split(PATH)
        option = _pick_path(field, entry, first, rest)
        if option is None:
            return None
        value = chosen_value(field.kind, option, rest)
        exact = _choice_only(entry)
    # Only Yes or No was matched, so the menu must turn out to offer just those once opened.
    only = list(YES_NO) if exact and not field.options else []
    return Answer(
        field_key=field.key,
        value=value,
        source="answer_bank",
        confidence=min(score / 100, DETERMINISTIC_CONFIDENCE),
        rationale=f"saved answer for {current_patterns(entry)[0]!r}",
        exact_name=exact,
        only_among=only,
    )
