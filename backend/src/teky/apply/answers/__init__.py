from collections.abc import Mapping, Sequence

from teky.apply.answers.bank import BANK_MIN_SCORE, BANK_MIN_SHAPE, bank_answer
from teky.apply.answers.facts import US_STATES
from teky.apply.answers.llm import (
    ANSWER_RULES,
    CUT_MAX_CONFIDENCE,
    ESSAY_MAX_CONFIDENCE,
    NEEDS_HUMAN,
    DraftAnswer,
    DraftAnswers,
    answer_request,
    answer_system,
    is_essay,
    llm_answers,
)
from teky.apply.answers.questionnaire import HOW_FOUND, asked_each_time, saved_answer
from teky.apply.answers.rules import RULES, deterministic_answer, relocation_option_answer
from teky.apply.answers.salary import posted_pay_range
from teky.apply.answers.source import asks_source, covered_pick, kept_pick, source_answer
from teky.apply.form import FormField
from teky.apply.profile import Profile
from teky.apply.sheet import PATH, Answer, AnswerSheet, Documents, JobContext, Unanswered
from teky.llm.base import LLM
from teky.resume.models import MasterResume

__all__ = [
    "ANSWER_RULES",
    "BANK_MIN_SCORE",
    "BANK_MIN_SHAPE",
    "CUT_MAX_CONFIDENCE",
    "ESSAY_MAX_CONFIDENCE",
    "NEEDS_HUMAN",
    "PATH",
    "RULES",
    "US_STATES",
    "DraftAnswer",
    "DraftAnswers",
    "answer_request",
    "answer_system",
    "bank_answer",
    "deterministic_answer",
    "is_essay",
    "llm_answers",
    "map_answers",
    "posted_pay_range",
    "relocation_option_answer",
    "source_answer",
]


async def map_answers(
    fields: Sequence[FormField],
    profile: Profile,
    *,
    master: MasterResume | None = None,
    documents: Documents | None = None,
    job: JobContext | None = None,
    llm: LLM | None = None,
    model: str = "",
    made_before: Mapping[str, tuple[FormField, Answer]] | None = None,
) -> AnswerSheet:
    """Profile and resume facts first, then saved answers, then an onsite question's relocation
    option, then where the job was found, and the LLM only for what's left. `made_before` holds
    what Teky itself answered on the form prepared before, with the field it answered."""
    results: dict[str, Answer | Unanswered] = {}
    leftover: list[FormField] = []
    how_found = saved_answer(profile, HOW_FOUND)
    for field in fields:
        result = deterministic_answer(field, profile, master=master, documents=documents, job=job)
        company = job.company if job else None
        if result is None and asked_each_time(field.label, profile, company):
            result = Unanswered(
                field_key=field.key, reason="you asked to answer this yourself each time"
            )
        if result is None:
            bank = profile.answer_bank
            pick = covered_pick(field)
            if asks_source(field) or pick is not None:
                # Where the job was really seen beats the saved answer, which source_answer
                # tries next, before its generic guesses.
                bank = [e for e in bank if e.question != HOW_FOUND]
            if pick is not None:
                before = (made_before or {}).get(field.key)
                result = kept_pick(
                    field, pick, bank, before, company=company, job=job, saved=how_found
                )
            else:
                result = (
                    bank_answer(field, bank, company)
                    or relocation_option_answer(field, profile)
                    or source_answer(field, job, how_found)
                )
        if result is not None:
            results[field.key] = result
        elif field.kind == "file":
            results[field.key] = Unanswered(field_key=field.key, reason="no document for it")
        else:
            leftover.append(field)

    if leftover and llm is not None:
        drafted = await llm_answers(
            llm, leftover, profile=profile, master=master, job=job, model=model
        )
        results.update((field.key, r) for field, r in zip(leftover, drafted, strict=True))
    for field in leftover:
        results.setdefault(
            field.key, Unanswered(field_key=field.key, reason="no rule or saved answer fits")
        )

    ordered = [results[field.key] for field in fields]
    return AnswerSheet(
        answers=[r for r in ordered if isinstance(r, Answer)],
        unanswered=[r for r in ordered if isinstance(r, Unanswered)],
    )
