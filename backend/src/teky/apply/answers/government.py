import re
from collections.abc import Sequence

from teky.apply.answers.bank import yes_no_pair
from teky.apply.answers.questionnaire import YES_NO, asked_wordings
from teky.apply.form import FormField
from teky.apply.profile import BankAnswer
from teky.apply.sheet import DETERMINISTIC_CONFIDENCE, Answer, equal_option, norm

# "As a government employee" and nothing else the question could also be asking after. Only
# "or official", the end or a plain linking word may follow: norm drops commas, so "employee,
# officer or director" would otherwise slip through, and "or contractor" asks about more.
_AS_EMPLOYEE = re.compile(
    r"\b(?:have|did|were|are) you\b.*\bas an? (?:current or former |former |current )?"
    r"government employee(?: or (?:an? )?official)?"
    r"(?:$| (?:for|involving|in|with|while|at|on|of|during|when)\b)"
)
# Another person, another kind of government tie, or a different question.
_OTHER_TIE = re.compile(
    r"\b(?:relative|family|spouse|household|related|know|foreign|debar|exclu|suspend|contractor"
    r"|consultant|vendor|agent|lobby|military)"
)
# Wanting, being able to, or never having been one: No would answer something else.
_NOT_DONE = re.compile(
    r"\b(?:willing|interested|able|open to|eligible|plan|intend|want|prefer|consider|never|not)\b"
)
# Someone besides him, in the label or only in its help text.
_OTHER_PERSON = re.compile(
    r"\byou(?:rself)? (?:or|and)\b|\b(?:anyone|someone|member|partner|significant other|parent"
    r"|sibling|child|live with|relationship)"
)
_OTHER_PERSON_HELP = re.compile(
    r"\b(?:family|relative|spouse|partner|household|member|anyone|someone|parent|sibling|child"
    r"|live with)"
)
# An allowlist: only the plain "ever, himself, any government" wording rules out every government
# job. A narrower government (state only, another country, government-owned), a time stretch or
# another person leaves the question to him. "The government" can mean one nation's, so it stops.
_EVER_EMPLOYED = re.compile(
    r"(?:have|were) you ever (?:been )?(?:employed by|worked for) (?:an? |any )?"
    r"(?:federal state (?:or|and) local )?government(?: (?:entity|agency|organization|body))?"
)
# His saved wording often lists examples, which don't narrow the question, unless they slip a
# time stretch or an exception in.
_EXAMPLES = re.compile(r"\(\s*e\.?\s*g\b\.?,?[^)]*\)", re.IGNORECASE)
_NARROWING = re.compile(
    r"\b(?:past|last|within|months?|years?|other than|excluding|except)\b", re.IGNORECASE
)
_ABOUT_GOVERNMENT_JOB = re.compile(
    r"\bgovernment\b.*\b(?:employ|work|serv)|\b(?:employ|work|serv).*\bgovernment\b"
)


def _never_in_government(bank: Sequence[BankAnswer]) -> str | None:
    found = None
    for entry in bank:
        if entry.field is not None:
            continue
        answer = norm(entry.answer)
        # A Yes about a government job anywhere, whatever its kind (review keeps a picked Yes
        # as a choice), contradicts the No: leave it to him.
        if answer.split()[:1] == ["yes"] and any(
            _ABOUT_GOVERNMENT_JOB.search(norm(p)) for p in entry.patterns
        ):
            return None
        if answer != "no" or entry.kind != "yes_no" or found is not None:
            continue
        found = next((p for p in entry.patterns if _EVER_EMPLOYED.fullmatch(_plain(p))), None)
    return found


def _plain(pattern: str) -> str:
    return norm(_EXAMPLES.sub(lambda m: m[0] if _NARROWING.search(m[0]) else " ", pattern))


def government_role_answer(
    field: FormField, bank: Sequence[BankAnswer], company: str | None = None
) -> Answer | None:
    """No to doing something "as a government employee", when he saved a No to ever having been
    employed by a government: a job he never held can't have been done. Anything else about
    government stays his to answer."""
    label = norm(field.label)
    if (
        not _AS_EMPLOYEE.search(label)
        or _OTHER_TIE.search(label)
        or _OTHER_PERSON.search(label)
        or _NOT_DONE.search(label)
        or _OTHER_PERSON_HELP.search(norm(field.help_text or ""))
        or not yes_no_pair(field)
    ):
        return None
    # His own answer to this very wording beats an inference from another one.
    asked = asked_wordings(field.label, company)
    if any(e.strict and any(norm(p) in asked for p in e.patterns) for e in bank):
        return None
    pattern = _never_in_government(bank)
    if pattern is None:
        return None
    option = equal_option(field.options or list(YES_NO), ["No"])
    if option is None:
        return None
    return Answer(
        field_key=field.key,
        value=option,
        source="answer_bank",
        confidence=DETERMINISTIC_CONFIDENCE,
        rationale=f"you saved No to {pattern!r}, so you never held that role",
        exact_name=True,
        only_among=list(YES_NO) if not field.options else [],
    )
