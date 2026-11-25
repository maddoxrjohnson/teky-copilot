import json
from collections.abc import Sequence

from teky.apply.form import FormField
from teky.apply.profile import Profile, ProfileEducation, Schema, resolve_education
from teky.apply.sheet import Answer, JobContext, Unanswered, is_placeholder, norm
from teky.apply.sheet import has as _has
from teky.llm.base import LLM
from teky.llm.untrusted import UNTRUSTED_NOTE, untrusted
from teky.resume.models import MasterResume, plain_text
from teky.resume.tailor import master_prompt

NEEDS_HUMAN = "needs_human"
ESSAY_MAX_CONFIDENCE = 0.6


_ESSAY = (
    "why",
    "tell us",
    "describe",
    "explain",
    "what excites",
    "what interests",
    "cover letter",
    "anything else",
    "additional information",
)


def is_essay(field: FormField) -> bool:
    return field.kind == "textarea" or (field.kind == "text" and _has(norm(field.label), _ESSAY))


class DraftAnswer(Schema):
    field_key: str
    value: str | list[str]
    confidence: float
    rationale: str


class DraftAnswers(Schema):
    answers: list[DraftAnswer]


ANSWER_RULES = f"""\
You fill in job application questions for the candidate below, using only their profile, \
their master resume and the job posting.

- Answer each question in the request by its key.
- When a question lists options, copy the value exactly from them. For a checkbox question \
the value is a list of the options to tick.
- Use only facts the profile or resume states, or that follow directly from them. If an \
answer would need a fact they don't give (years with a tool the resume doesn't show, a \
certification, a referral, a past salary, a desired or expected salary or pay \
rate, a security clearance, a county), set value to "{NEEDS_HUMAN}". Never guess at those.
- Only the resume's experience section is employment. Projects, even ones still under way, \
are not employers or jobs: never give a project as a current or past company or job title.
- Agreements, attestations and consent checkboxes are the candidate's to make: answer \
"{NEEDS_HUMAN}".
- Open questions (why this company, tell us about a project): draft a short answer in the \
candidate's own voice, first person and plain, at most four sentences, built from resume \
facts and what the posting says. No cliches and no claims the resume doesn't support.
- confidence: from 0 to 1, how sure you are that this is correct and what the candidate \
would say. 1 means the profile or resume states it outright.
- rationale: one short sentence saying where the answer came from."""


def _profile_prompt(profile: Profile, education: ProfileEducation | None) -> str:
    # The salary range is for scoring jobs; the rules work out what an application asks for.
    # Other names may be kept for a school the resume no longer lists.
    facts = profile.model_dump(
        mode="json",
        exclude={
            "eeo",
            "answer_bank",
            "ask_each_time",
            "education",
            "salary_expectation",
            "school_other_names",
        },
    )
    if education:
        facts["education"] = education.model_dump(mode="json")
    return f"# Candidate profile\n\n{json.dumps(facts, indent=2)}"


def answer_system(profile: Profile, master: MasterResume | None) -> str:
    parts = [
        ANSWER_RULES,
        UNTRUSTED_NOTE,
        _profile_prompt(profile, resolve_education(profile, master)),
    ]
    if master:
        # Code spans are resume markup; a form box would show the backticks.
        parts.append(plain_text(master_prompt(master)))
    return "\n\n".join(parts)


def answer_request(fields: Sequence[FormField], job: JobContext | None) -> str:
    questions = [
        field.model_dump(
            include={"key", "label", "kind", "required", "options", "help_text", "section"},
            exclude_none=True,
        )
        for field in fields
    ]
    posting = (
        untrusted(
            json.dumps(
                {"title": job.title, "company": job.company, "description": job.description}
            ),
            source="job posting",
        )
        if job
        else "(no posting text)"
    )
    # Labels, help text and options come off the company's page, as untrusted as the posting.
    form = untrusted(json.dumps(questions, indent=2), source="application form")
    return f"Job posting:\n{posting}\n\nQuestions:\n{form}"


def _check_draft(field: FormField, draft: DraftAnswer) -> Answer | Unanswered:
    def unanswered(reason: str) -> Unanswered:
        return Unanswered(field_key=field.key, reason=reason)

    value = draft.value
    if value == NEEDS_HUMAN or (isinstance(value, list) and NEEDS_HUMAN in value):
        return unanswered(f"needs a human: {draft.rationale}")
    if field.is_choice:
        chosen = value if isinstance(value, list) else [value]
        if field.kind != "checkbox" and len(chosen) != 1:
            return unanswered(f"expected one option, got {chosen!r}")
        if not chosen or any(choice not in field.options for choice in chosen):
            return unanswered(f"{value!r} is not one of the options")
        chosen = [choice for choice in chosen if not is_placeholder(choice)]
        if not chosen:
            return unanswered("left blank: the model chose the placeholder")
        value = chosen if field.kind == "checkbox" else chosen[0]
    elif not isinstance(value, str) or not value.strip():
        return unanswered(f"expected text, got {value!r}")
    else:
        value = plain_text(value)
    confidence = min(max(draft.confidence, 0.0), 1.0)
    if is_essay(field):
        confidence = min(confidence, ESSAY_MAX_CONFIDENCE)
    return Answer(
        field_key=field.key,
        value=value,
        source="llm",
        confidence=confidence,
        rationale=draft.rationale,
    )


async def llm_answers(
    llm: LLM,
    fields: Sequence[FormField],
    *,
    profile: Profile,
    master: MasterResume | None,
    job: JobContext | None,
    model: str,
) -> list[Answer | Unanswered]:
    drafts = await llm.structured(
        system=answer_system(profile, master),
        messages=[{"role": "user", "content": answer_request(fields, job)}],
        schema=DraftAnswers,
        model=model,
        cache_system=True,
    )
    by_key = {draft.field_key: draft for draft in drafts.answers}
    return [
        _check_draft(field, by_key[field.key])
        if field.key in by_key
        else Unanswered(field_key=field.key, reason="the model gave no answer")
        for field in fields
    ]
