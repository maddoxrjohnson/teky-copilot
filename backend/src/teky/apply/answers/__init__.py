import re
from collections.abc import Iterable, Mapping, Sequence

from teky.apply.answers.agreements import (
    accuracy_warranty_answer,
    demographic_consent_answer,
    newsletter_answer,
    terms_box_answer,
    terms_read_ack_answer,
)
from teky.apply.answers.bank import BANK_MIN_SCORE, BANK_MIN_SHAPE, bank_answer, yes_no_pair
from teky.apply.answers.cover_letter import earlier_letter, letter_answer
from teky.apply.answers.facts import US_STATES
from teky.apply.answers.former_employer import former_employer_answer
from teky.apply.answers.government import government_role_answer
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
from teky.apply.answers.meaning import Meanings, meaning_answers
from teky.apply.answers.questionnaire import (
    BY_ID,
    HOW_FOUND,
    PROFILE_QUESTIONS,
    QUESTIONS,
    SMS_OPT_IN,
    STRICT_SCORE,
    Question,
    asked_each_time,
    asks_sms_opt_in,
    blocked,
    question_score,
    saved_answer,
)
from teky.apply.answers.rules import (
    RULES,
    asks_cover_letter_file,
    deterministic_answer,
    relocation_option_answer,
)
from teky.apply.answers.salary import posted_pay_range
from teky.apply.answers.source import asks_source, covered_pick, kept_pick, source_answer
from teky.apply.answers.system_fields import end_dates_left_off, system_field
from teky.apply.form import TEXT_KINDS, FormField
from teky.apply.profile import BankAnswer, Profile, resolve_education
from teky.apply.sheet import (
    PATH,
    Answer,
    AnswerSheet,
    Documents,
    JobContext,
    Unanswered,
    has,
    norm,
)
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


def _same_link(url: str) -> str:
    scheme, sep, rest = url.strip().partition("://")
    host, slash, path = rest.partition("/")
    return f"{scheme.lower()}{sep}{host.lower()}{slash}{path}".rstrip("/")


def _drop_repeated_links(
    drafted: Iterable[tuple[FormField, Answer | Unanswered]],
    fields: Sequence[FormField],
    results: Mapping[str, Answer | Unanswered],
    profile: Profile,
) -> list[tuple[FormField, Answer | Unanswered]]:
    """An optional box ("Other", "Additional links") whose draft only repeats a profile link
    another box already holds is left blank, so it can't stop the application on a low score."""
    links = {_same_link(url) for url in profile.links.model_dump().values() if url}
    label_of = {field.key: field.label for field in fields}
    given = {
        _same_link(r.value): label_of[key]
        for key, r in results.items()
        if isinstance(r, Answer) and r.source == "profile" and isinstance(r.value, str)
        if _same_link(r.value) in links
    }
    kept: list[tuple[FormField, Answer | Unanswered]] = []
    for field, result in drafted:
        label = (
            given.get(_same_link(result.value))
            if isinstance(result, Answer)
            and isinstance(result.value, str)
            and not field.required
            and field.kind in TEXT_KINDS
            else None
        )
        if label:
            kept.append(
                (
                    field,
                    Unanswered(
                        field_key=field.key,
                        reason=f"left blank: repeats the link already given for {label}",
                    ),
                )
            )
        else:
            kept.append((field, result))
    return kept


def _drafts_cover_letter(field: FormField, documents: Documents | None) -> bool:
    # Only a required upload with no letter on hand, and only where the draft has a place to go.
    return (
        documents is not None
        and documents.drafts_dir is not None
        and documents.cover_letter is None
        and field.kind == "file"
        and field.required
        and asks_cover_letter_file(field)
    )


async def _file_the_letters(
    fields: Sequence[FormField],
    drafted: Sequence[Answer | Unanswered],
    letters: set[str],
    documents: Documents | None,
    name: str,
) -> list[Answer | Unanswered]:
    if documents is None or documents.drafts_dir is None:
        return list(drafted)
    return [
        await letter_answer(r, documents, documents.drafts_dir, name) if field.key in letters else r
        for field, r in zip(fields, drafted, strict=True)
    ]


async def _settle_letters(
    fields: Sequence[FormField], documents: Documents | None, name: str, *, can_draft: bool
) -> tuple[dict[str, Answer | Unanswered], list[FormField]]:
    """The required cover-letter uploads with no letter on hand. One draft per job: a later
    prepare reuses it (or stops, if it was removed); the first drafts it the way an essay is, to
    be saved as the file."""
    settled: dict[str, Answer | Unanswered] = {}
    to_draft: list[FormField] = []
    if documents is None or documents.drafts_dir is None:
        return settled, to_draft
    for field in fields:
        if not _drafts_cover_letter(field, documents):
            continue
        earlier = await earlier_letter(field.key, documents.drafts_dir, name)
        if earlier is not None:
            settled[field.key] = earlier
        elif can_draft:
            to_draft.append(field.model_copy(update={"kind": "textarea", "options": []}))
    return settled, to_draft


def _system_field_unanswered(field: FormField, saved: BankAnswer | None) -> Unanswered:
    if saved is not None:
        # bank_answer found no option equal to it, so it can't be reused on this form.
        reason = (
            f"interview recording consent is yours to choose; your saved answer '{saved.answer}' "
            "isn't one of this form's choices, so the answer you give here replaces it for "
            "later Ashby forms"
        )
    else:
        reason = (
            "interview recording consent is yours to choose; the answer you give here is "
            "reused on later Ashby forms"
        )
    return Unanswered(field_key=field.key, reason=reason)


def _sms_stop(field: FormField, profile: Profile, company: str | None) -> Unanswered | None:
    """Consent to texts is his own choice: never the model's, never a default."""
    if not asks_sms_opt_in(field):
        return None
    # Saving an answer only helps a plain wording with plain Yes/No choices; any other needs him
    # on this form.
    plain = (
        yes_no_pair(field)
        and question_score(field.label, BY_ID[SMS_OPT_IN], company) >= STRICT_SCORE
    )
    if saved_answer(profile, SMS_OPT_IN) is None and plain:
        reason = (
            "whether employers may text or WhatsApp you is your choice: "
            "answer it under Your answers"
        )
    else:
        reason = (
            "this asks about texts or WhatsApp in a way your saved yes/no can't answer: "
            "answer it here"
        )
    return Unanswered(field_key=field.key, reason=reason)


_COMMUNITY_WORDS = (
    "communities of interest",
    "community of interest",
    "employee resource group",
    "employee resource groups",
    "business resource group",
    "business resource groups",
    "affinity group",
    "affinity groups",
    "affinity network",
    "affinity networks",
    "employee network",
    "employee networks",
    "inclusion network",
    "inclusion networks",
    "diversity network",
    "diversity networks",
    "erg",
    "ergs",
)


def _community_choice(field: FormField) -> Unanswered | None:
    """Which employee community or resource group to join is his own choice, not a profile
    fact, so the model never drafts one. A bare "community" is left alone: talent-community
    opt-ins are the newsletter rule's."""
    if not has(norm(field.label), _COMMUNITY_WORDS):
        return None
    if field.required:
        return Unanswered(field_key=field.key, reason="this is yours to answer")
    return Unanswered(
        field_key=field.key,
        reason="left blank: which employee communities to join is yours to choose",
    )


# Non-compete questions are worded too many ways for its patterns to catch, and the model must
# never claim one. NDAs and non-solicits are left out: they're a separate question.
_NON_COMPETE_WORDS = re.compile(
    r"\b(?:non compete|noncompete|non competition|restrictive covenants?)\b"
)
# Nothing depends on these, so the usual guess beats a stop.
_GUESSED = frozenset({HOW_FOUND, SMS_OPT_IN, "alert_frequency"})


def _question_stop(field: FormField, question: Question, profile: Profile) -> Unanswered:
    if saved_answer(profile, question.id) is None:
        reason = f"this is yours to answer: save {question.prompt!r} under Your answers"
    else:
        # bank_answer already had its chance, so the saved answer didn't fit here.
        reason = (
            f"your saved answer to {question.prompt!r} doesn't fit this wording or its "
            "choices; answer it here"
        )
    return Unanswered(field_key=field.key, reason=reason)


def _your_answers_stop(
    field: FormField, profile: Profile, company: str | None
) -> Unanswered | None:
    """A Your answers question that nothing saved or ruled on has filled: his to say, not the
    model's, which never sees his saved answers. Profile questions are the rules' to stop on."""
    non_compete = BY_ID["non_compete"]
    asked = f"{field.label} {field.help_text or ''}"
    if _NON_COMPETE_WORDS.search(norm(asked)):
        # A wording the question itself excludes can never be filled from it.
        if blocked(asked, non_compete):
            return Unanswered(field_key=field.key, reason="this is yours to answer")
        return _question_stop(field, non_compete, profile)
    # A held clearance's level is in the profile, which the model sees.
    held = profile.work_authorization.clearance is not None
    for question in QUESTIONS:
        if (
            question.id in PROFILE_QUESTIONS
            or question.id in _GUESSED
            or (question.id == "clearance" and held)
        ):
            continue
        if question_score(field.label, question, company) >= STRICT_SCORE:
            return _question_stop(field, question, profile)
    return None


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
    travel_ok: bool | None = None,
    tick_terms_boxes: bool = False,
    meanings: Meanings | None = None,
) -> AnswerSheet:
    """Profile and resume facts first, then saved answers, then an onsite question's relocation
    option, then where the job was found, then a saved answer to a question `meanings` agrees
    means the same, and the LLM only for what's left. `made_before` holds what Teky itself
    answered on the form prepared before, with the field it answered."""
    settled, leftover = await _settle_letters(
        fields, documents, profile.full_name, can_draft=llm is not None
    )
    results: dict[str, Answer | Unanswered] = dict(settled)
    # His own choice, made once on a form and reused: never the LLM's or a label rule's.
    results.update(
        (
            f.key,
            bank_answer(f, profile.answer_bank)
            or _system_field_unanswered(
                f, next((e for e in profile.answer_bank if e.field == system_field(f)), None)
            ),
        )
        for f in fields
        if system_field(f) is not None
    )
    letters = {field.key for field in leftover}
    how_found = saved_answer(profile, HOW_FOUND)
    for field in fields:
        if field.key in results or field.key in letters:
            continue
        result = deterministic_answer(
            field, profile, master=master, documents=documents, job=job, travel_ok=travel_ok
        )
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
                    former_employer_answer(field, profile, master, company)
                    or government_role_answer(field, bank, company)
                    or bank_answer(field, bank, company)
                    or newsletter_answer(field, company)
                    # Plain terms boxes only, and only when his Settings switch is on.
                    or (
                        (
                            terms_box_answer(field, company)
                            or terms_read_ack_answer(field, company)
                            or accuracy_warranty_answer(field, company)
                            or demographic_consent_answer(field, company)
                        )
                        if tick_terms_boxes
                        else None
                    )
                    or relocation_option_answer(field, profile)
                    or source_answer(field, job, how_found)
                    or _sms_stop(field, profile, company)
                    or _community_choice(field)
                    or _your_answers_stop(field, profile, company)
                )
        if result is not None:
            results[field.key] = result
        elif field.kind == "file":
            results[field.key] = Unanswered(field_key=field.key, reason="no document for it")
        else:
            leftover.append(field)

    reused = (
        await meaning_answers(
            [f for f in leftover if f.key not in letters],
            profile,
            job.company if job else None,
            meanings,
            travel_ok=travel_ok,
            educated=resolve_education(profile, master) is not None,
        )
        if meanings is not None
        else {}
    )
    results.update(reused)
    leftover = [f for f in leftover if f.key not in reused]
    if leftover and llm is not None:
        drafted = await llm_answers(
            llm, leftover, profile=profile, master=master, job=job, model=model
        )
        drafted = await _file_the_letters(leftover, drafted, letters, documents, profile.full_name)
        results.update(
            (field.key, r)
            for field, r in _drop_repeated_links(
                zip(leftover, drafted, strict=True), fields, results, profile
            )
        )
    for field in leftover:
        results.setdefault(
            field.key, Unanswered(field_key=field.key, reason="no rule or saved answer fits")
        )
    results.update(end_dates_left_off(results))

    ordered = [results[field.key] for field in fields]
    return AnswerSheet(
        answers=[r for r in ordered if isinstance(r, Answer)],
        unanswered=[r for r in ordered if isinstance(r, Unanswered)],
    )
