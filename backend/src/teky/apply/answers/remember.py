from collections.abc import Sequence

from teky.apply.answers.eeo import asks_eeo
from teky.apply.answers.questionnaire import asked_wordings, names_company
from teky.apply.answers.source import asks_where_found
from teky.apply.answers.system_fields import system_field
from teky.apply.form import FormField
from teky.apply.profile import AnswerKind, BankAnswer
from teky.apply.sheet import equal_option, has, norm

# "If yes, please explain" and the like follow a question without saying it, so the same label
# means something else on every form.
_FOLLOW_UP = frozenset(
    {"if", "yes", "no", "so", "please", "explain", "specify", "describe", "provide", "details"}
    | {"detail", "other", "list", "elaborate", "the", "a", "an", "here", "below", "above"}
)
_MIN_WORDS = 4
# Questions about this job or employer that don't name it: an answer written for one company
# would be filled, word for word, at the next.
_ABOUT_THIS_JOB = (
    "why",
    "work here",
    "with us",
    "join us",
    "this role",
    "this position",
    "this opportunity",
    "this job",
    "this team",
    "interested in",
    "excites you",
)


def unrememberable(field: FormField, company: str | None) -> str | None:
    """Why an answer to this field mustn't be saved for every job, or None when it may."""
    if system_field(field) is not None:
        return None
    label = asked_wordings(field.label, None)[0]
    words = [w for w in label.split() if w not in _FOLLOW_UP]
    refusals = (
        (field.kind == "file", "documents are attached from the resume"),
        (asks_eeo(field), "equal opportunity answers aren't saved for next time"),
        (asks_where_found(field), "where you saw the job is answered for each job"),
        (
            names_company(field.label, company),
            "it asks about this company, so the answer wouldn't fit another",
        ),
        (has(label, _ABOUT_THIS_JOB), "it asks about this job, so the answer wouldn't fit another"),
        # The saved wording drops punctuation, so C++ and C# would both read as "c".
        (
            "+" in field.label or "#" in field.label,
            "its wording has symbols the saved answer can't keep apart",
        ),
        (
            field.label == field.key or len(words) < _MIN_WORDS,
            "the label doesn't say the whole question",
        ),
    )
    return next((why for refused, why in refusals if refused), None)


# Where a wrong answer kept for every job costs more than being asked again.
_WEIGHTY = (
    "authorized",
    "authorised",
    "authorization",
    "authorisation",
    "eligible",
    "eligibility",
    "legally",
    "sponsor",
    "sponsorship",
    "visa",
    "citizen",
    "citizenship",
    "right to work",
    "work permit",
    "permanent resident",
    "green card",
    "immigration",
    "h1b",
    "h 1b",
    "convicted",
    "conviction",
    "felony",
    "criminal",
    "background check",
    "drug",
    "clearance",
    "non compete",
    "noncompete",
    "non solicitation",
)


def remember_by_default(field: FormField) -> bool:
    """Whether review starts with the remember tick ticked. Not for a system field, whose first
    answer is kept and a ticked edit would replace, nor where a mistake is costly."""
    return system_field(field) is None and not has(norm(field.label), _WEIGHTY)


def remember(
    bank: Sequence[BankAnswer], label: str, answer: str, kind: AnswerKind, company: str | None
) -> list[BankAnswer]:
    """The bank with this answer kept for this question's exact wording, in place of one
    remembered for the same wording before."""
    pattern = asked_wordings(label, company)[0]
    kept = [
        e
        for e in bank
        if e.field is not None or e not in remembered(bank) or norm(e.patterns[0]) != pattern
    ]
    return [*kept, BankAnswer(patterns=[pattern], answer=answer, kind=kind, strict=True)]


def remember_field(
    bank: Sequence[BankAnswer],
    path: str,
    label: str,
    answer: str,
    *,
    replace: bool,
    options: Sequence[str],
) -> list[BankAnswer]:
    """The bank with this answer kept for a system field. One already kept for it stays unless
    `replace`, so a later edit in review doesn't overwrite what he chose first; one that is none
    of this form's `options` can't be reused here, so his pick takes its place."""
    if existing := next((e for e in bank if e.field == path), None):
        if not replace and equal_option(options, [existing.answer]) is not None:
            return list(bank)
        bank = [e for e in bank if e.field != path]
    entry = BankAnswer(
        patterns=[norm(label)], answer=answer, kind="choice", strict=True, field=path
    )
    return [*bank, entry]


def remembered(bank: Sequence[BankAnswer]) -> list[BankAnswer]:
    return [e for e in bank if e.strict and e.question is None]
