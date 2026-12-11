import json
import re
from collections.abc import Sequence
from datetime import date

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
# Below the essay fill floor, so a cut answer is always reviewed even when essay drafts fill.
CUT_MAX_CONFIDENCE = 0.3


_ABBREVIATIONS = frozenset(
    {"mr", "mrs", "ms", "dr", "st", "jr", "sr", "inc", "ltd", "co", "vs", "etc"}
)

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
rate, a security clearance, a county, relatives or family working at the company, having \
worked for the company before, having worked for its competitors, clients or partners, \
conflicts of interest, agreements or non-competes that restrict where they can work), set value to \
"{NEEDS_HUMAN}". Never guess at those.
- Only the resume's experience section is employment. Projects, even ones still under way, \
are not employers or jobs: never give a project as a current or past company or job title.
- Agreements, attestations and consent checkboxes are the candidate's to make: answer \
"{NEEDS_HUMAN}".
- Open questions (why this company, tell us about a project): draft a short answer in the \
candidate's own voice, first person and plain, at most four sentences, built from resume \
facts and what the posting says. No cliches and no claims the resume doesn't support.
- A cover letter question, unlike the limit above, asks for a short letter of at most three \
short paragraphs in the candidate's own voice, built only from resume facts and what the \
posting says. No claims the resume doesn't support, and no salary, clearance or referral \
facts. If the posting text is empty, set value to "{NEEDS_HUMAN}".
- Options measured from today or from an offer ("in the next few months", "within 4 weeks of \
an offer") are judged against today's date and the profile's earliest_start. If none is \
true, set value to "{NEEDS_HUMAN}".
- When a question has max_length, the value must be at most that many characters.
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


# Only with experience on the resume, and never when he answers this himself on each form.
WORKED_THERE_RULE = f"""\
- One exception to the list above: a plain question whether they have ever or previously \
worked for or been employed by the company they're applying to, offering just Yes and No, \
follows from the experience section. Yes only when an employer there is that company by name, \
No when none could be it. If one might be it under another name, or the question asks whether \
they work there currently, about a time window (such as the last 5 years), about its \
subsidiaries or affiliates, or about work there as a contractor, through an agency or as an \
intern, set value to "{NEEDS_HUMAN}"."""


def answer_system(profile: Profile, master: MasterResume | None) -> str:
    worked_there = (
        bool(master and master.experience) and "former_employee" not in profile.ask_each_time
    )
    parts = [
        ANSWER_RULES + ("\n" + WORKED_THERE_RULE if worked_there else ""),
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
            include={
                "key",
                "label",
                "kind",
                "required",
                "options",
                "help_text",
                "section",
                "max_length",
            },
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
    # In the request rather than the system prompt, which stays the same from day to day.
    return (
        f"Today's date: {date.today().isoformat()}\n\nJob posting:\n{posting}\n\nQuestions:\n{form}"
    )


def _abbreviation_before(upto: str) -> bool:
    if not upto.endswith("."):
        return False
    word = upto.rsplit(maxsplit=1)[-1].lstrip("([\"'")
    return bool(re.fullmatch(r"(?:[A-Za-z]\.)+", word)) or word[:-1].lower() in _ABBREVIATIONS


def _text_value(field: FormField, value: object) -> str | Unanswered:
    if not isinstance(value, str) or not value.strip():
        return Unanswered(field_key=field.key, reason=f"expected text, got {value!r}")
    text = plain_text(value)
    limit = field.max_length
    if not limit or len(text) <= limit:
        return text
    # Cutting at a sentence end only removes text, so it can't add a claim. A lowercase next word
    # means an abbreviation such as "e.g.", not a sentence end; so is an initialism or title before
    # a capital ("the U.S. Census"). Skipping a real end only leaves fewer places to cut.
    ends = [
        m.end()
        for m in re.finditer(r"[.!?](?=\s+[^a-z\s]|\s*$)", text)
        if m.end() <= limit and not _abbreviation_before(text[: m.end()])
    ]
    if not ends:
        reason = f"the draft is {len(text)} characters; the box takes {limit}"
        return Unanswered(field_key=field.key, reason=reason)
    return text[: ends[-1]].rstrip()


def _check_draft(field: FormField, draft: DraftAnswer) -> Answer | Unanswered:
    def unanswered(reason: str) -> Unanswered:
        return Unanswered(field_key=field.key, reason=reason)

    value = draft.value
    rationale = draft.rationale
    cut = False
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
    else:
        text = _text_value(field, value)
        if isinstance(text, Unanswered):
            return text
        if isinstance(value, str) and text != plain_text(value):
            # A later sentence may have qualified the kept ones, so review has to see the cut.
            rationale = f"{rationale} (cut to fit the box's {field.max_length} characters)"
            cut = True
        value = text
    confidence = min(max(draft.confidence, 0.0), 1.0)
    if is_essay(field):
        confidence = min(confidence, ESSAY_MAX_CONFIDENCE)
    if cut:
        confidence = min(confidence, CUT_MAX_CONFIDENCE)
    return Answer(
        field_key=field.key,
        value=value,
        source="llm",
        confidence=confidence,
        rationale=rationale,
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
