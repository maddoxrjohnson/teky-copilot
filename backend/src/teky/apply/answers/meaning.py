"""Which questions may take his saved answer to a differently worded question that means the same:
only facts and preferences. Consents, pay, essays and anything about one company or job stay
with the rules that already stop on them, or with him."""

import re
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Protocol

from pydantic import BaseModel

from teky.apply.answers.agreements import HELP_BLOCKERS
from teky.apply.answers.bank import yes_no_pair
from teky.apply.answers.eeo import asks_eeo
from teky.apply.answers.llm import is_essay
from teky.apply.answers.questionnaire import (
    BY_ID,
    EARLIEST_START,
    HOW_FOUND,
    PROFILE_QUESTIONS,
    RELOCATE,
    SMS_OPT_IN,
    TEXT_WORDS,
    asked_each_time,
    asked_wordings,
    asks_sms_opt_in,
    question_score,
    saved_answer,
)
from teky.apply.answers.remember import unrememberable
from teky.apply.answers.rules import TRAVEL_AMOUNT
from teky.apply.answers.salary import PAY_WORDS
from teky.apply.answers.source import asks_where_found
from teky.apply.answers.system_fields import system_field
from teky.apply.form import CHOICE_KINDS, FormField
from teky.apply.profile import BankAnswer, Profile
from teky.apply.sheet import (
    PATH,
    PLACEHOLDERS,
    Answer,
    Reused,
    chosen_value,
    equal_option,
    has,
    norm,
    pick_option,
    plain_answer,
)
from teky.llm.untrusted import UNTRUSTED_NOTE, untrusted

# Help-text blockers that name the very facts and preferences reuse is for: on a question
# rather than a terms box they ask about him, not for his consent. "authoriz" would bar
# "authorized to work"; the consent verb is caught below instead.
_FACTS = frozenset(
    (
        "travel",
        "relocat",
        "citizen",
        "clearance",
        "eligib",
        "sponsor",
        "requir",
        "shift",
        "manager",
        "supervisor",
        "responsib",
        "authoriz",
        "authoris",
    )
)
# "background" alone would bar "What is your educational background?"; checks are caught here.
_KEPT_WORDS = re.compile(
    r"\b(?:"
    + "|".join(re.escape(w) for w in HELP_BLOCKERS if w not in _FACTS | {"background"})
    + r"|background (?:check|screen|investigat)|transcri|note ?taker|otter|metaview|brighthire"
    + r"|terms|conditions|privacy|polic(?:y|ies))"
)
# By prefix, so "agreeing" and "acknowledgement" count but "acceptable" doesn't.
_AGREEING_VERBS = re.compile(
    r"\b(?:accept(?!abl)|agree|acknowledg|consent|authori[sz]es?\b|certif(?:y|ies)\b|attest)"
)
_MORE_TEXT_WORDS = re.compile(r"\b(?:txt|imessage)\b")
_PAY = re.compile(r"[$€£¥]|\b\d+k\b|\b(?:base|equity|bonus\w*|ote|per (?:hour|year|annum))\b")
# Wordings that ask about this job's requirements or this employer without naming either, which
# remember() writes as "this company" too.
_ABOUT_THIS_JOB = re.compile(
    r"\b(?:qualif|the (?:position|role|job)\b|job description|posting"
    r"|(?:described|listed|outlined|stated) (?:above|below)|essential functions"
    r"|this (?:company|organi[sz]ation|employer|opening|role|position|opportunity|job|team)\b"
    r"|our\b(?! offices?\b)|(?:for|by|with|join) us\b|here\b|referr"
    r"|interested in|excites you)"
)
# Words that ask a question he answers on each form, however it's worded.
_EACH_TIME_WORDS = {
    "clearance": ("clearance",),
    "former_employee": (
        "worked here",
        "employed here",
        "worked for",
        "worked at",
        "employed by",
        "employed with",
        "employed at",
        "previously employ",
        "former employee",
        "past employee",
        "rehire",
    ),
    "relatives": ("relative", "family"),
    "onsite": ("onsite", "on site", "office", "in person", "commut", "hybrid"),
    "notice_period": ("notice",),
    "outside_us": ("outside", "other than the united states", "abroad", "international"),
    "alert_frequency": ("alert",),
    "non_compete": ("compet", "solicit", "restrictive", "non disclosure"),
    "military_support": ("military", "defense", "defence"),
    "conflict_of_interest": ("conflict",),
    "disciplinary_action": ("disciplin",),
    RELOCATE: ("relocat",),
    EARLIEST_START: ("start",),
}
# Below STRICT_SCORE: a looser match to a question he answers himself is still his to answer.
_EACH_TIME_SCORE = 70
_SHORT_ANSWER_WORDS = 20

_NUMBER_WORDS = (
    {
        w: str(n)
        for n, w in enumerate(
            [
                "zero",
                "one",
                "two",
                "three",
                "four",
                "five",
                "six",
                "seven",
                "eight",
                "nine",
                "ten",
                "eleven",
                "twelve",
                "thirteen",
                "fourteen",
                "fifteen",
                "sixteen",
                "seventeen",
                "eighteen",
                "nineteen",
                "twenty",
            ]
        )
    }
    | {
        w: str(n * 10)
        for n, w in enumerate(
            ["thirty", "forty", "fifty", "sixty", "seventy", "eighty", "ninety"], 3
        )
    }
    | {"hundred": "100"}
)
_ORDINALS = {
    w: f"{n}th"
    for n, w in enumerate(
        ["first", "second", "third", "fourth", "fifth", "sixth", "seventh", "eighth", "ninth"], 1
    )
}
_ORDINAL = re.compile(r"(\d+)(?:st|nd|rd|th)")
# "one of our offices", "which one": a pronoun, not a count.
_NOT_A_COUNT_BEFORE = frozenset({"which", "any", "each", "every", "no", "the", "this", "that"})
_SENTENCE_END = re.compile(r"[.?!:;]\s+|^\s*\d+[.)]\s*")

_NUMBER = rf"(?:\d+|(?:{'|'.join(_NUMBER_WORDS)})(?: (?:{'|'.join(_NUMBER_WORDS)}))?)"
_NOT_A_PLACE = (
    "and|or|if|but|not|nor|our|your|their|my|the|a|an|this|that|these|those|one|any|each|every"
    "|some|all|of|in|at|on|to|from|near|with|for|by|as|is|are|be|being|been|do|does|currently"
    "|requir\\w*|offices?|site|locations?|headquarters|hq|city|area|region|today|now|time|weeks?"
    "|days?|months?|years?|percent|remote|hybrid|onsite|person|please|you|we|they|company|team"
    "|clients?|customers?|other|than|another|countr\\w*|where|within|distance|home|"
    + "|".join(_NUMBER_WORDS)
)
_PLACE_WORD = rf"(?!(?:{_NOT_A_PLACE})\b)[a-z]+"
_PLACE = rf"(?P<detail>{_PLACE_WORD}(?: {_PLACE_WORD}){{0,2}})"
_WILLING = (
    r"(?:(?:are you|would you be|will you be|(?:please )?confirm (?:that )?you are"
    r"|please indicate (?:if|whether) you are) )?"
    r"(?:willing|able|open|comfortable|available|prepared)(?: to)?"
)
_SUBJECT = rf"(?:{_WILLING}|(?:can|could|would|will) you)"
_DAYS = rf"(?: {_NUMBER} days? (?:a|per|each) week)?"
_ARRANGEMENT = (
    r"(?:(?P<hybrid>hybrid)"
    r"|(?P<onsite>on site|onsite|in person|in (?:an |the )?office|from (?:an |the )?office))"
)
# Hybrid isn't on site, and neither is how many days a week: each office template names its kind
# with a group, and only the same kind matches.
_OFFICE_KINDS = ("hybrid", "onsite", "days")
_AI_KIND = (
    r"(?:ai|llm|genai|generative ai)(?: (?:coding|code|programming|developer))?"
    r" (?:tools?|assistants?|agents?|pair programmers?)"
)
_AI_NAMED = r"(?:github copilot|copilot|chatgpt|claude code|claude|cursor|gemini|codex)"
_AI_NAMES = rf"(?P<detail>{_AI_NAMED}(?: (?:or|and) {_AI_NAMED})?)"
_AI_USED = (
    r"(?:have you (?:ever )?used|do you (?:have (?:any )?)?experience (?:using|with)"
    r"|are you familiar with|do you use)"
)
_AI_WHERE = r"(?: (?:in your (?:daily |day to day |everyday )?work|at work|professionally))?"
# The only questions whose saved answer may fill another wording: plain facts and preferences
# that read the same on every form. The whole label must fit, so nothing can be tacked on ("and
# share your data", "to write your application", "required"); the detail group is a place or a
# tool that must match too.
_TEMPLATES = {
    family: [re.compile(t) for t in templates]
    for family, templates in {
        "travel": [
            rf"{_SUBJECT} travel(?:ing)?(?: (?:up to )?{_NUMBER}(?: percent)?(?: of the time)?)?"
            r"(?: for (?:work|business|client visits))?",
            rf"is (?:{_NUMBER} (?:percent )?)?travel(?: of up to {_NUMBER}(?: percent)?)?"
            r" acceptable(?: to you)?",
            r"(?:how much|what (?:percentage|percent) of) travel (?:are you|would you be)"
            r" (?:willing to do|comfortable with|open to)",
        ],
        "relocation": [
            rf"{_SUBJECT} (?:consider )?relocat(?:e|ing|ion)(?: to {_PLACE})?(?: for work)?",
        ],
        "onsite": [
            rf"{_SUBJECT} (?:work|working|be|being) {_ARRANGEMENT}"
            rf"(?: (?:in|at|from|near|out of) {_PLACE})?{_DAYS}",
            # No commuting or living-nearby template: those hinge on where each job is.
            r"(?P<days>)how many days (?:a|per) week (?:are you|would you be)"
            r" (?:willing|able|open|comfortable) to work (?:on site|onsite|in person"
            r"|in (?:the |an )?office)",
        ],
        "notice_period": [
            r"(?:what is |what s )?(?:your )?(?:current )?notice period",
            r"how much notice (?:do|would|will) you (?:need to give|need|have to give|require)"
            r"(?: (?:to )?your (?:current )?employer)?",
        ],
        "education_level": [
            r"(?:what is )?(?:(?:your|the) )?highest (?:level of education|degree|education level"
            r"|level of schooling|educational attainment)(?: (?:(?:you have|you ve|you) )?"
            r"(?:completed|earned|attained|achieved|obtained|received))?",
            r"(?:what is )?(?:your )?(?:level of education|education level"
            r"|educational attainment)(?: completed)?",
        ],
        "programming_language": [
            r"(?:what is )?your (?:preferred|favorite|favourite|strongest|primary)"
            r" (?:programming|coding) language",
            r"(?:which|what) (?:programming|coding) language (?:are you (?:most comfortable"
            r"|strongest|most proficient)(?: (?:coding|programming|working))?(?: in)?"
            r"|do you prefer(?: to use)?"
            r"|is your (?:strongest|preferred|favorite|favourite|primary))",
            r"(?:preferred|primary) (?:programming|coding) language",
        ],
        # His own experience with the tools; "are you using" could mean on this application.
        "ai_tools": [
            rf"{_AI_USED} {_AI_KIND}(?: (?:such as|like|e g|including) {_AI_NAMES})?{_AI_WHERE}",
            rf"{_AI_USED} {_AI_NAMES}{_AI_WHERE}",
        ],
        "citizenship": [
            rf"are you an? {_PLACE} citizen(?: or national)?",
            rf"are you a citizen of (?:the )?{_PLACE}",
            r"(?:what is )?your (?:country of )?citizenship",
            r"(?:what is your )?country of citizenship",
        ],
    }.items()
}
_CONFIRM = re.compile(r"^\W*(?:please\s+)?confirm\s+(?:that\s+)?", re.IGNORECASE)


def _fit(text: str) -> tuple[str, str] | None:
    """The family whose template the whole wording fits, and its place or tool, if any (after the
    kind of office work, for that family)."""
    words = norm(text)
    for family, templates in _TEMPLATES.items():
        for template in templates:
            if found := template.fullmatch(words):
                groups = found.groupdict()
                detail = (groups.get("detail") or "").replace(" ", "")
                kind = next((k for k in _OFFICE_KINDS if groups.get(k) is not None), None)
                return family, detail if kind is None else f"{kind}:{detail}"
    return None


def _unconfirmed(label: str) -> str:
    # Confirming he's willing to travel or move states a preference; only a label that fits a
    # family whole may drop its "confirm" before the consent words are looked for.
    return _CONFIRM.sub("", label) if _fit(label) else label


def _kept_wording(text: str) -> str | None:
    words = norm(text)
    if TEXT_WORDS.search(words) or _MORE_TEXT_WORDS.search(words):
        return "texting him is his own consent to give"
    if _AGREEING_VERBS.search(words) or _KEPT_WORDS.search(words):
        return "it asks for a consent or a statement he keeps for himself"
    if has(words, PAY_WORDS) or _PAY.search(text.lower()):
        return "pay is answered by the salary rules or by him"
    if has(words, ("cover letter",)):
        return "a cover letter is written for each job"
    return None


def _wording_barred(label: str) -> str | None:
    """Why a question worded so mustn't take a saved answer by meaning, from its words alone."""
    asked = FormField(key="#wording", label=label, kind="text")
    refusals = (
        (asks_eeo(asked), "equal opportunity answers aren't saved for next time"),
        (asks_where_found(asked), "where you saw the job is answered for each job"),
        (
            bool(_ABOUT_THIS_JOB.search(norm(label))),
            "it asks about this job or employer, so the answer wouldn't fit another",
        ),
        (is_essay(asked), "an essay is written for each job"),
    )
    return _kept_wording(_unconfirmed(label)) or next(
        (why for refused, why in refusals if refused), None
    )


def _each_time(label: str, profile: Profile, company: str | None) -> bool:
    words = f" {norm(label)}"
    for question_id in profile.ask_each_time:
        if any(f" {w}" in words for w in _EACH_TIME_WORDS.get(question_id, ())):
            return True
        question = BY_ID.get(question_id)
        if question and question_score(label, question, company) >= _EACH_TIME_SCORE:
            return True
    return False


def reuse_barred(field: FormField, company: str | None, profile: Profile) -> str | None:
    """Why this field mustn't take a saved answer to a question that only means the same, or
    None when it may."""
    if system_field(field) is not None:
        return "a system field is answered from its own saved answer"
    real_options = [o for o in field.options if norm(o) not in PLACEHOLDERS]
    refusals = (
        (
            _names_part_of(field.label, company),
            "it asks about this company, so the answer wouldn't fit another",
        ),
        (
            asked_each_time(field.label, profile, company) is not None
            or _each_time(field.label, profile, company),
            "he answers this one himself on each form",
        ),
        (asks_sms_opt_in(field), "texting him is his own consent to give"),
        # A lone box or option is picked to agree to something, whatever its label says.
        (
            field.kind in CHOICE_KINDS and len(real_options) <= 1,
            "a lone option is a consent he keeps for himself",
        ),
        (is_essay(field), "an essay is written for each job"),
    )
    return (
        unrememberable(field, company)
        or _kept_wording(
            " ".join([_unconfirmed(field.label), field.help_text or "", *field.options])
        )
        or _wording_barred(field.label)
        or next((why for refused, why in refusals if refused), None)
    )


def remember_barred(field: FormField, company: str | None, profile: Profile) -> str | None:
    """Why an answer to this field mustn't be saved for every job, or None when it may. A saved
    wording is filled before the texting, consent and terms rules, so whatever bars reuse by
    meaning bars it here too. A system field keeps its own saved answer instead."""
    if system_field(field) is not None:
        return None
    real_options = [o for o in field.options if norm(o) not in PLACEHOLDERS]
    if field.kind == "checkbox" and len(real_options) > 1:
        return "several can be picked, and one saved pick would leave out the rest"
    return reuse_barred(field, company, profile)


def reuse_allowed(field: FormField, company: str | None, profile: Profile) -> bool:
    """Whether this field may take a saved answer to a question that only means the same: its
    whole label fits a family and nothing bars it. The caller must also check reusable()."""
    return _fit(field.label) is not None and reuse_barred(field, company, profile) is None


def _names_part_of(label: str, company: str | None) -> bool:
    # "Have you interviewed with Northwind?" from Northwind Traders: names_company wants the whole
    # name, less a legal suffix.
    words = {w for w in norm(company or "").split() if len(w) >= 4}
    return bool(words & _names(label))


def reusable(entry: BankAnswer, field: FormField, profile: Profile) -> bool:
    """Whether a saved answer may fill this field, worded differently from its own: both fit the
    same family, with the same numbers and places. The caller must also check reuse_allowed()."""
    if entry.field is not None or entry.question in (SMS_OPT_IN, HOW_FOUND):
        return False
    if entry.question in PROFILE_QUESTIONS or entry.question in profile.ask_each_time:
        return False
    if len(entry.answer.split()) > _SHORT_ANSWER_WORDS:
        return False
    wording = entry.patterns[0]
    fit = _fit(wording)
    if fit is None or fit != _fit(field.label) or plainly_different(wording, field.label):
        return False
    return _wording_barred(wording) is None and not _each_time(wording, profile, None)


def _numbers(text: str) -> set[str]:
    words = [_ORDINAL.sub(r"\1th", w) for w in norm(text.replace(",", "")).split()]
    numbers = set()
    for i, word in enumerate(words):
        if word == "one" and (
            i + 1 == len(words)
            or words[i + 1] == "of"
            or (i > 0 and words[i - 1] in _NOT_A_COUNT_BEFORE)
        ):
            continue
        if word.isdigit() or _ORDINAL.fullmatch(word):
            numbers.add(word)
        elif word in _NUMBER_WORDS or word in _ORDINALS:
            numbers.add(_NUMBER_WORDS.get(word) or _ORDINALS[word])
    return numbers


def _names(text: str) -> set[str]:
    """Capitalised words that don't start a sentence: places, mostly, and tools or employers."""
    names = set()
    for sentence in _SENTENCE_END.split(text):
        for word in re.findall(r"[A-Za-z][A-Za-z.'&-]*", sentence)[1:]:
            if word[0].isupper() and word.split("'")[0] != "I":
                names.add(norm(word).replace(" ", ""))
    return names


def plainly_different(a: str, b: str) -> bool:
    """Two wordings that differ in a number or a name, so no model is asked whether they mean
    the same. A name capitalised in one and written in the other in lower case, as Title Case
    labels do, isn't a difference."""
    if _numbers(a) != _numbers(b):
        return True
    words_a, words_b = set(norm(a).split()), set(norm(b).split())
    only_a = {n for n in _names(a) if n not in words_b and n not in _names(b)}
    only_b = {n for n in _names(b) if n not in words_a and n not in _names(a)}
    return bool(only_a or only_b)


def fit_key(text: str) -> tuple[str, str, tuple[str, ...]] | None:
    """The family, place or tool, and numbers of the template a wording fits, or None: two
    wordings with different keys never mean the same."""
    fit = _fit(text)
    return None if fit is None else (*fit, tuple(sorted(_numbers(text))))


def same_fit(a: str, b: str) -> bool:
    """Whether two wordings fit the same family with the same place, tool and numbers: the only
    pairs the model is ever asked about."""
    fit = _fit(a)
    return fit is not None and fit == _fit(b) and not plainly_different(a, b)


# Bumping it re-asks every wording the model has placed; his own splits stay.
MEANING_PROMPT_VERSION = 1

MEANING_SYSTEM = f"""\
You compare questions from job application forms. A candidate saved answers to the known \
questions; a new question may take one of those answers only if it asks exactly the same thing, \
so the same answer is true for both.

For each numbered new question, reply with the id of the known question it asks the same \
thing as, choosing only from the ids listed after it, or "none". These make it a different \
question: a different number, time window, place, company, employer or degree; a different \
work arrangement, where hybrid, on site, commuting, living nearby and days a week are each \
their own (on site, in office and in person are one arrangement); or asking more or less \
than the known question. When in doubt, reply "none". Give one verdict per new question.

{UNTRUSTED_NOTE}"""


class MeaningVerdict(BaseModel):
    number: int
    same_as: str


class MeaningVerdicts(BaseModel):
    verdicts: list[MeaningVerdict]


@dataclass(frozen=True, slots=True)
class Classification:
    system: str
    content: str
    choices: tuple[frozenset[str], ...]

    def read(self, reply: MeaningVerdicts) -> list[str | None]:
        """Per new wording, the known id the model placed it with, or None: for "none", an id
        not offered for it, no verdict or two different ones."""
        said: dict[int, set[str]] = {}
        for verdict in reply.verdicts:
            said.setdefault(verdict.number, set()).add(verdict.same_as.strip())
        placed: list[str | None] = []
        for number, choices in enumerate(self.choices, 1):
            ids = said.get(number, set())
            only = next(iter(ids)) if len(ids) == 1 else None
            placed.append(only if only in choices else None)
        return placed


def classify(
    new: Sequence[tuple[str, Collection[str]]], known: Mapping[str, str]
) -> Classification:
    """The request asking which known wording (by id) each new wording means, each offered only
    the ids its saved-answer pairs allow."""
    lines = ["Known questions:", *(f"{i}: {wording}" for i, wording in known.items()), ""]
    lines.append("New questions:")
    for number, (wording, ids) in enumerate(new, 1):
        lines.append(f"{number}. {wording} ({' or '.join(sorted(ids))} or none)")
    return Classification(
        system=MEANING_SYSTEM,
        content=untrusted("\n".join(lines), source="application form questions"),
        choices=tuple(frozenset(ids) for _, ids in new),
    )


REUSED_CONFIDENCE = 0.8


class Meanings(Protocol):
    async def same(self, pairs: Iterable[tuple[str, str]]) -> set[tuple[str, str]]: ...


async def meaning_answers(
    fields: Sequence[FormField],
    profile: Profile,
    company: str | None,
    meanings: Meanings,
    *,
    travel_ok: bool | None = None,
    educated: bool = False,
) -> dict[str, Answer]:
    """Saved answers to differently worded questions that mean the same, by field key. Only pairs
    that pass reuse_allowed() and reusable() are offered, so the check can veto a match but never
    make one; all of a page's pairs go in one batch."""
    offered: dict[tuple[str, str], list[tuple[FormField, BankAnswer]]] = {}
    for field in fields:
        if not reuse_allowed(field, company, profile):
            continue
        entries = [e for e in profile.answer_bank if reusable(e, field, profile)]
        # Saved answers that disagree are never offered: the check agreeing with only one of them
        # mustn't pick which wins.
        if not entries or len({norm(e.answer) for e in entries}) > 1:
            continue
        if not _agrees(field, entries[0].answer, profile, travel_ok=travel_ok, educated=educated):
            continue
        asked = asked_wordings(field.label, company)[0]
        for entry in entries:
            pair = (asked, asked_wordings(entry.patterns[0], company)[0])
            offered.setdefault(pair, []).append((field, entry))
    if not offered:
        return {}
    agreed = await meanings.same(list(offered))
    answers: dict[str, Answer] = {}
    for pair, found in offered.items():
        if pair not in agreed:
            continue
        for field, entry in found:
            if field.key not in answers and (answer := _reused_answer(field, entry)):
                answers[field.key] = answer
    return answers


_US = frozenset({"us", "usa", "unitedstates", "unitedstatesofamerica", "america", "american"})


def _agrees(
    field: FormField, answer: str, profile: Profile, *, travel_ok: bool | None, educated: bool
) -> bool:
    """Whether a saved answer agrees with what his Settings or profile already say on the field's
    topic, which the rules answer the same form from; False where that can't be told."""
    fit = _fit(field.label)
    if fit is None:
        return False
    family, detail = fit
    said: bool | str | None = None
    if family == "travel":
        # Plain travel comes from his Settings switch alone, as travel_answer has it, and an amount
        # only in the help text asks more than the label the saved answer was matched on.
        in_label = TRAVEL_AMOUNT.search(field.label.lower())
        in_help = TRAVEL_AMOUNT.search((field.help_text or "").lower())
        if (travel_ok is None and not in_label and not in_help) or (in_help and not in_label):
            return False
        said = travel_ok
    elif family == "relocation":
        said = profile.willing_to_relocate
    elif family == "onsite":
        said = saved_answer(profile, "onsite")
    elif family == "notice_period":
        said = saved_answer(profile, "notice_period")
    elif family == "education_level":
        # His degree is in the profile, but no level a form names can be told from its wording.
        return not educated
    elif family == "citizenship":
        said = profile.work_authorization.us_citizen
        if said is not None and detail not in _US:
            # Another country is free; "your country of citizenship" can't be told from a yes or
            # no about the US.
            return bool(detail)
    if said is None:
        return True
    if isinstance(said, bool):
        said = "yes" if said else "no"
    return norm(answer) == norm(said)


def _reused_answer(field: FormField, entry: BankAnswer) -> Answer | None:
    value: str | list[str] = plain_answer(field.kind, entry.answer)
    exact = False
    if field.kind in CHOICE_KINDS:
        first, *rest = entry.answer.split(PATH)
        question = BY_ID.get(entry.question or "")
        if (
            entry.kind == "yes_no"
            or norm(first) in {"yes", "no"}
            or yes_no_pair(field)
            or (question is not None and question.choice_only)
        ):
            # Never loosely: "Yes, with sponsorship" says more than the saved "Yes".
            option = equal_option(field.options, [first])
            exact = True
        else:
            option = pick_option(field.options, [first])
        if option is None:
            return None
        value = chosen_value(field.kind, option, rest)
    wording = entry.patterns[0]
    return Answer(
        field_key=field.key,
        value=value,
        source="answer_bank",
        confidence=REUSED_CONFIDENCE,
        rationale=f"means the same as your saved answer for {wording!r}",
        exact_name=exact,
        reused=Reused(wording=wording, how="meaning"),
    )
