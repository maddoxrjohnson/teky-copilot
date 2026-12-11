import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date
from typing import Any, Literal

from rapidfuzz import fuzz

from teky.apply.form import CHOICE_KINDS, FormField
from teky.apply.profile import BankAnswer, Profile, SalaryRange
from teky.apply.sheet import norm

QuestionKind = Literal["choice", "text", "date", "salary_range"]
QuestionStatus = Literal["answered", "unanswered", "ask_each_time"]
# A date travels as an ISO string, a salary range as its own object.
Value = str | SalaryRange
YES_NO = ("Yes", "No")


@dataclass(frozen=True)
class Question:
    id: str
    prompt: str
    kind: QuestionKind
    patterns: tuple[str, ...]
    options: tuple[str, ...] = ()
    # What the page offers first; never saved until the user saves it.
    suggested: str | None = None
    hint: str | None = None
    # Raised for questions added later, so the banner comes back for them.
    added: int = 1
    # Words that make a label a different question even when it scores like a pattern: "Would
    # you sign a non-compete?" asks about the future, not what he has signed. Each is matched
    # from the start of a word, so "violat" covers "violated".
    blocked: tuple[str, ...] = ()
    # Fills only a plain Yes/No pair, never a prefix or close pick among other options. A combobox
    # whose rows aren't read yet is opened at fill time and filled only if it offers just those.
    choice_only: bool = False
    # The label must pass this too, or nothing saved fills it.
    requires: Callable[[str], bool] | None = None
    # Standard boilerplate sentences after the question are left out before matching it.
    ignore_disclosures: bool = False


SALARY = "salary_range"
RELOCATE = "relocate"
EARLIEST_START = "earliest_start"
HOW_FOUND = "how_found"
SMS_OPT_IN = "sms_opt_in"
# These live in the profile's own fields, which the rules answer before any saved answer.
PROFILE_QUESTIONS = frozenset({SALARY, RELOCATE, EARLIEST_START})

_NON_COMPETE_BLOCKED = (
    "willing",
    "will you",
    "would you",
    "are you open",
    "violat",
    "visa",
    "background check",
    "relocat",
)

# Relatives at, or past work for, a client or vendor of the company are conflict-of-interest
# questions his saved answer about the company itself doesn't cover.
_BUSINESS_PARTNER = ("client", "customer", "vendor", "supplier", "partner")

# Words that make a label look like a text-message question (WhatsApp counts as one). They decide
# both what stops for him and whether his saved answer may fill at all.
TEXT_WORDS = re.compile(r"\b(text me|text you|a text|texts|text messages?|texting|sms|whatsapp)\b")
_PERMISSION_WORDS = re.compile(
    r"\b(ok|okay|consent|agree|opt|receive|may we|can we|permission|subscribe|updates)\b"
)


# Wordings his yes/no to being texted can't answer: an opt-out flips it, other channels, terms
# and whether the number takes texts are other questions. Phrases, since "not" would hit
# "notification".
_SMS_BLOCKED = (
    "opt out",
    "unsubscribe",
    "do not",
    "don t",
    "not consent",
    "email",
    "e mail",
    "call",
    "terms",
    "able to",
    "capable",
    "can this",
    "is this number",
    "rather not",
    "stop",
    "phone",
    "policy",
    "did you",
    "other jobs",
    "not ",
    "isn t ",
    "aren t ",
    "won t ",
    "can t ",
    "never",
    "no longer",
    "revok",
    "withdr",
    "deny",
    "denie",
    "declin",
    "reject",
    "refus",
    # Messages from someone other than the hiring team, which his yes/no doesn't cover.
    "partner",
    "affiliat",
    "third part",
    "marketing",
    "promot",
    # Topics beyond updates on his applications; long patterns still score 90 with them added.
    "role",
    "job",
    "position",
    "opening",
    "opportunit",
    "alert",
    "event",
    "newsletter",
    "survey",
    "no text",
    "no sms",
    "zero",
    "fewer",
    "less",
    # Contractions typed without the apostrophe.
    "isnt",
    "arent",
    "dont",
    "doesnt",
    "wont",
    "cant",
    "wouldnt",
)


# Whole sentences of the usual texting disclosure that forms append to an opt-in question; they
# only describe what Yes and No mean. Matched on norm() text, so "and/or" reads "and or".
_SMS_DISCLOSURES = tuple(
    re.compile(p)
    for p in (
        r"message (?:and )?data rates may apply(?: and message frequency (?:may )?var(?:y|ies))?",
        r"if you select no we will only communicate with you via email and or "
        r"(?:tele)?phone calls?",
        r"if you select yes and change your mind you can (?:always )?reply stop to opt out",
        r"reply stop to (?:opt out|unsubscribe)(?: at any time)?",
        r"reply help for help",
    )
)


def _without_disclosures(label: str) -> str:
    """The label minus recognised disclosure sentences that come after a question; any other
    sentence stays, so what it says still counts."""
    sentences = re.split(r"(?<=[?!])\s+|(?<=[a-z]{2}\.)\s+", label.strip())
    kept = []
    after_question = False
    for sentence in sentences:
        words = norm(sentence)
        if not (after_question and any(d.fullmatch(words) for d in _SMS_DISCLOSURES)):
            kept.append(sentence)
        after_question = after_question or sentence.endswith("?")
    return " ".join(kept)


def sms_opt_in_label(label: str) -> bool:
    words = norm(label)
    return bool(TEXT_WORDS.search(words) and _PERMISSION_WORDS.search(words))


# norm turns "didn't" into "didn t";
# the second branch is the same words typed without the apostrophe.
_CONTRACTED_NOT = re.compile(
    r"\b(?:\w+n t|(?:ai|are|ca|could|did|do|does|had|has|have|is|might|must|need|sha|should"
    r"|was|were|wo|would)nt)\b"
)


def _plain_sms_label(label: str) -> bool:
    return sms_opt_in_label(label) and not _CONTRACTED_NOT.search(norm(label))


def asks_sms_opt_in(field: FormField) -> bool:
    """A yes/no or box asking whether employers may text him; a box for a number to text is a
    contact question the profile rules answer."""
    return field.kind in CHOICE_KINDS and sms_opt_in_label(field.label)


# Patterns are wordings real forms used; a saved answer matches a question that reads like one.
QUESTIONS: tuple[Question, ...] = (
    Question(
        id=SALARY,
        prompt="What yearly salary range are you looking for?",
        kind="salary_range",
        patterns=("What are your salary expectations?", "Desired salary"),
    ),
    Question(
        id=RELOCATE,
        prompt="Are you willing to relocate for a job?",
        kind="choice",
        options=YES_NO,
        patterns=("Are you willing to relocate?",),
    ),
    Question(
        id="onsite",
        prompt="Can you work in the office up to five days a week, if it's in commuting distance "
        "or you'd move for the job?",
        kind="choice",
        options=YES_NO,
        patterns=(
            "Are you able to work from our office three days per week?",
            "Are you able to work in the office three days per week?",
            "Are you available to work onsite a minimum of three days per week?",
            "Are you willing and able to work onsite at our office five days per week?",
            "Are you willing and able to commute to our office 2-3 days per week?",
            "Are you willing and able to commute onsite to our office for this role?",
            "Are you able to commit to being in one of our offices 3 days per week?",
            "Are you able to commit to being in the office 3 days a week?",
            "Are you open to working in-person in one of our offices?",
            "Given how quickly we're scaling and the level of collaboration this work requires, "
            "this role is fully onsite with the team. Are you willing to commit to this?",
        ),
    ),
    Question(
        id=EARLIEST_START,
        prompt="What's the earliest date you could start a new job?",
        kind="date",
        patterns=("When can you start?", "Earliest start date"),
    ),
    Question(
        id="notice_period",
        prompt="How much notice do you need to give before you can start?",
        kind="text",
        hint="For example: None, 2 weeks, 30 days",
        patterns=(
            "Notice period",
            "What is your notice period?",
            "How much notice do you need to give your current employer?",
        ),
    ),
    Question(
        id="relatives",
        prompt="Do you have relatives or close relationships working at the companies you "
        "apply to?",
        kind="choice",
        options=YES_NO,
        patterns=(
            "Do you have any relatives or family members currently employed at this company?",
            "Do you have any relatives currently working for this company or any of its "
            "subsidiaries?",
            "Do you have any family members or people you have close relationships with who "
            "work for this company?",
            "Do you have any existing family members at this company?",
            "Are you a relative of a current employee of this company?",
            "Are you related to a current employee of this company?",
        ),
        blocked=_BUSINESS_PARTNER,
    ),
    Question(
        id="former_employee",
        prompt="Have you ever worked for a company you're applying to?",
        kind="choice",
        options=YES_NO,
        suggested="No",
        hint="When your resume lists jobs, it decides this for each company; this answer is "
        "used only when it can't. Choose Ask me each time to always answer it yourself.",
        patterns=(
            "Have you previously been employed by this company?",
            "Have you previously been employed at this company for any length of time?",
            "Have you previously worked for this organization?",
            "Have you been previously employed with us?",
            "Have you ever been employed by this company or any of its subsidiaries?",
            "Do you now or have you previously worked for this company or any of its subsidiaries?",
            "Have you ever worked at this company before?",
            "Have you ever been employed by this company in the past?",
        ),
        blocked=(*_BUSINESS_PARTNER, "a company", "any company"),
    ),
    Question(
        id="outside_us",
        prompt="Are you open to roles based outside the U.S.?",
        kind="choice",
        options=YES_NO,
        patterns=(
            "Are you open to working outside the United States?",
            "Are you willing to work in a country other than the United States?",
            "Would you consider roles based outside the U.S.?",
        ),
    ),
    Question(
        id=HOW_FOUND,
        prompt="When Teky can't tell where a job was found, how should it answer "
        "“how did you hear about us”?",
        kind="text",
        hint="Where the job was really seen still comes first. For example: LinkedIn",
        patterns=(
            "How did you hear about us?",
            "How did you hear about this job?",
            "How did you hear about this position?",
            "How did you hear about this role?",
            "How did you hear about this opportunity?",
            "Please tell us how you heard about this opportunity.",
            "Where did you find this posting?",
            "How did you first learn about this company as an employer?",
        ),
    ),
    Question(
        id="alert_frequency",
        prompt="When a careers site offers job alerts, how often should they come, in days?",
        kind="text",
        hint="For example: 7",
        patterns=(
            "Select how often (in days) to receive an alert:",
            "How often would you like to receive job alerts?",
        ),
    ),
    Question(
        id="clearance",
        prompt="Do you currently hold an active U.S. security clearance?",
        kind="choice",
        options=YES_NO,
        patterns=(
            "Do you hold a US Security Clearance?",
            "Do you currently hold an active U.S. government security clearance?",
            "Do you possess any type of Government Clearance?",
        ),
    ),
    Question(
        id="non_compete",
        prompt="Are you bound by a non-compete or other agreement that could restrict you "
        "from taking a new job?",
        kind="choice",
        options=YES_NO,
        patterns=(
            "Do you have an agreement between you and your current or former employer that may "
            "restrict your ability to accept this offer of employment?",
            "Have you entered into any restrictive covenant, non-compete agreement, or "
            "non-disclosure agreement which could restrict you from performing any duties?",
            "Do you have any contractual or policy restrictions (e.g.: non-competition, "
            "non-solicitation, non-disclosure clauses, or an employment agreement restriction)?",
            "Are you currently subject to any agreement (such as a non-compete, "
            "non-solicitation, non-disclosure, or similar restriction) that could limit your "
            "ability to perform this role?",
            "Have you entered into a non-disclosure or non-compete agreement or understanding "
            "of any kind?",
            "Are you currently subject to any restrictive covenants in an employment agreement "
            "or contract (i.e. non-competition, non-solicitation provisions)?",
            "Have you signed any non-compete agreement or customer non-solicit agreement with "
            "your current or former employer or any other agreement that might restrict you "
            "from performing the duties of this position?",
            "Are you subject to any employment restrictions, such as a non-compete agreement, "
            "or otherwise have restrictions on your ability to solicit customers from your "
            "current or former employer?",
            "Have you entered into an agreement (such as a non-competition or non-solicitation "
            "agreement) with your current employer, or any former employer or other party, "
            "that might restrict your ability to work for this company?",
            "Are you subject to a non-compete or other agreement, or aware of other "
            "circumstances, that would preclude or restrict your employment with this company?",
            "Are you subject to any continuing employment restrictions or obligations with your "
            "current or former employer? These restrictions (for example, non-competition or "
            "non-solicitation) may affect your ability to work for this company.",
            "Are you currently party to any employment, consulting or personal services "
            "agreement that (i) restricts your right to terminate such agreements or (ii) "
            "restricts your right to work for this company immediately upon hire?",
        ),
        blocked=_NON_COMPETE_BLOCKED,
    ),
    Question(
        id="military_support",
        prompt="Is there any reason you couldn't fully contribute to work that supports the "
        "U.S. military and allied forces?",
        kind="choice",
        options=YES_NO,
        patterns=(
            "Are there any reasons why you would not be able to fully contribute in support of "
            "the U.S. military and allied forces?",
        ),
    ),
    Question(
        id="conflict_of_interest",
        prompt="Do you have any conflict of interest with this job, such as outside work, "
        "board roles or relationships that would conflict?",
        kind="choice",
        options=YES_NO,
        patterns=(
            "Conflict of interest",
            "Do you have any conflicts of interest?",
            "Do you have any potential conflicts of interest?",
        ),
        added=2,
    ),
    Question(
        id="disciplinary_action",
        prompt="Have you had, or do you expect, disciplinary action on a professional licence "
        "or certification?",
        kind="choice",
        options=YES_NO,
        patterns=(
            "Have you had, or do you expect, disciplinary action on a professional licence or "
            "certification?",
            "Have you ever had disciplinary action taken against a professional license or "
            "certification?",
        ),
        added=2,
        blocked=("terminat", "fired", "dismiss", "discharg", "convict", "crime", "arrest"),
    ),
    Question(
        id=SMS_OPT_IN,
        prompt=(
            "Is it OK for employers to text you (SMS or WhatsApp) updates about your applications?"
        ),
        kind="choice",
        options=YES_NO,
        suggested="No",
        hint="Teky gives this answer only when a form words it plainly; others stop for you.",
        patterns=(
            "It's ok to text me updates on my application.",
            "Do you consent to receive text messages?",
            "Do you consent to receive SMS messages?",
            "I agree to receive text messages about my application",
            "Do you agree to receive text messages about your application?",
            "Can we text you about your application?",
            "Would you like to opt in to text messages?",
            "Do you opt-in to receive WhatsApp messages?",
            "Do you opt-in to receive WhatsApp messages from this company?",
            "Would you like to receive communications via SMS and/or WhatsApp to the number "
            "provided on your application?",
        ),
        added=3,
        blocked=_SMS_BLOCKED,
        choice_only=True,
        requires=_plain_sms_label,
        ignore_disclosures=True,
    ),
)

BY_ID = {q.id: q for q in QUESTIONS}
LATEST = max(q.added for q in QUESTIONS)


# A whole-wording match, unlike the looser one for answers typed into the profile by hand: a
# saved "No" to "Have you worked for this company?" mustn't answer "...for a competitor?".
STRICT_SCORE = 90
_COMPANY_SUFFIXES = frozenset({"inc", "llc", "corp", "corporation", "co", "ltd", "company"})


def _company_names(company: str | None) -> list[str]:
    words = norm(company or "").split()
    names = {" ".join(words)}
    while words and words[-1] in _COMPANY_SUFFIXES:
        words = words[:-1]
        names.add(" ".join(words))
    return sorted((n for n in names if n), key=len, reverse=True)


def names_company(text: str, company: str | None) -> bool:
    words = norm(text)
    return any(re.search(rf"\b{re.escape(n)}\b", words) for n in _company_names(company))


def asked_wordings(label: str, company: str | None) -> list[str]:
    """The label and each question inside it, its numbering dropped and the company it names
    called "this company", the way the patterns say it."""
    # A full stop ends a sentence only after a word, so "U.S. military" stays whole.
    sentences = re.split(r"(?<=[?!])\s+|(?<=[a-z]{2}\.)\s+", label.strip())
    questions = [p for p in sentences if p.endswith("?")]
    wordings = []
    for piece in [label, *questions]:
        text = norm(re.sub(r"^\s*\d+[.)]\s*", "", piece))
        for name in _company_names(company):
            text = re.sub(rf"\b{re.escape(name)}\b", "this company", text)
        wordings.append(text)
    return wordings


def strict_score(label: str, patterns: Sequence[str], company: str | None) -> float:
    asked = asked_wordings(label, company)
    return max((fuzz.token_sort_ratio(norm(p), a) for p in patterns for a in asked), default=0)


def blocked(label: str, question: Question) -> bool:
    words = norm(label)
    return any(re.search(rf"\b{re.escape(b)}", words) for b in question.blocked)


def question_score(label: str, question: Question, company: str | None) -> float:
    """strict_score against a question's patterns, zero when the label has a blocked word."""
    if question.ignore_disclosures:
        label = _without_disclosures(label)
    if blocked(label, question):
        return 0
    if question.requires is not None and not question.requires(label):
        return 0
    return strict_score(label, question.patterns, company)


def asked_each_time(label: str, profile: Profile, company: str | None) -> Question | None:
    """The question he chose to answer himself on each form, when this field asks it."""
    for question in (BY_ID.get(i) for i in profile.ask_each_time):
        # The profile ones are left blank instead, which the rules already stop on.
        if (
            question
            and question.id not in PROFILE_QUESTIONS
            and question_score(label, question, company) >= STRICT_SCORE
        ):
            return question
    return None


def current_patterns(entry: BankAnswer) -> Sequence[str]:
    # An answer saved from a question matches its wordings as they are in code now.
    question = BY_ID.get(entry.question) if entry.question else None
    return question.patterns if question else entry.patterns


def saved_answer(profile: Profile, question_id: str) -> str | None:
    return next((e.answer for e in profile.answer_bank if e.question == question_id), None)


class InvalidValue(ValueError):
    pass


def current_answer(profile: Profile, question: Question) -> Value | None:
    match question.id:
        case "salary_range":
            return profile.salary_expectation
        case "relocate":
            return "Yes" if profile.willing_to_relocate else "No"
        case "earliest_start":
            return profile.earliest_start.isoformat() if profile.earliest_start else None
    return saved_answer(profile, question.id)


def status(profile: Profile, question: Question) -> QuestionStatus:
    if current_answer(profile, question) is not None:
        return "answered"
    return "ask_each_time" if question.id in profile.ask_each_time else "unanswered"


def with_answer(
    profile: Profile, question: Question, value: Value | None, *, ask_each_time: bool = False
) -> Profile:
    """The profile with this question answered, left to ask each time, or, with neither,
    cleared."""
    if value is not None and ask_each_time:
        raise InvalidValue("give an answer or ask each time, not both")
    if question.id == RELOCATE and value is None:
        raise InvalidValue("relocation is always answered yes or no")
    checked = None if value is None else _checked(question, value)
    update: dict[str, Any] = {
        "ask_each_time": [
            *(i for i in profile.ask_each_time if i != question.id),
            *([question.id] if ask_each_time else []),
        ]
    }
    if question.id == SALARY:
        update["salary_expectation"] = checked
    elif question.id == RELOCATE:
        update["willing_to_relocate"] = checked == "Yes"
    elif question.id == EARLIEST_START:
        update["earliest_start"] = checked
    else:
        bank = [e for e in profile.answer_bank if e.question != question.id]
        if isinstance(checked, str):
            bank.append(
                BankAnswer(
                    patterns=list(question.patterns),
                    answer=checked,
                    kind="choice" if question.kind == "choice" else "text",
                    question=question.id,
                )
            )
        update["answer_bank"] = bank
    return Profile.model_validate(profile.model_dump() | update)


def _checked(question: Question, value: Value) -> str | date | SalaryRange:
    if question.kind == "salary_range":
        if not isinstance(value, SalaryRange):
            raise InvalidValue("a salary range needs a min and a max")
        return value
    if not isinstance(value, str) or not value.strip():
        raise InvalidValue("the answer is empty")
    text = value.strip()
    if question.kind == "choice" and text not in question.options:
        raise InvalidValue(f"the answer must be one of {', '.join(question.options)}")
    if question.kind == "date":
        try:
            return date.fromisoformat(text)
        except ValueError as exc:
            raise InvalidValue("the answer must be a date like 2027-01-04") from exc
    return text
