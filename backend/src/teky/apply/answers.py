import json
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date
from typing import Literal

from rapidfuzz import fuzz

from teky.apply.entries import degree_aliases, entry_answer
from teky.apply.form import FormField
from teky.apply.profile import BankAnswer, Profile, ProfileEducation, Schema, resolve_education
from teky.apply.sheet import (
    DETERMINISTIC_CONFIDENCE,
    Answer,
    AnswerSheet,
    Documents,
    FileRef,
    JobContext,
    Source,
    Unanswered,
    norm,
    pick_option,
)
from teky.apply.sheet import has as _has
from teky.llm.base import LLM
from teky.llm.untrusted import UNTRUSTED_NOTE, untrusted
from teky.resume.models import MasterResume, plain_text
from teky.resume.tailor import master_prompt

# Between the steps of an answer down a menu's nested lists.
PATH = " > "

NEEDS_HUMAN = "needs_human"
ESSAY_MAX_CONFIDENCE = 0.6
BANK_MIN_SCORE = 86
# The same words in much the same order and length too: a long question that only contains a
# saved one's words ("...how did you investigate the problem...") is a different question.
BANK_MIN_SHAPE = 50


@dataclass(frozen=True, slots=True)
class _Context:
    profile: Profile
    education: ProfileEducation | None
    master: MasterResume | None
    documents: Documents
    job: JobContext | None = None


@dataclass(frozen=True, slots=True)
class _Fact:
    value: str | bool | date | FileRef | None
    source: Source = "profile"
    missing: str = ""
    # Extra spellings tried against a dropdown's options, after the value itself.
    aliases: tuple[str, ...] = ()


_US = ("United States", "United States of America", "USA", "US")


def _country(ctx: _Context, _: FormField) -> _Fact:
    country = ctx.profile.address.country
    return _Fact(country, aliases=_US if country in _US else ())


def _mobile(_: _Context, __: FormField) -> _Fact:
    # The number in the profile is the one Teky gives everywhere; it's taken to be a cell.
    return _Fact("Mobile", aliases=("Cell", "Mobile Phone", "Cell Phone"))


def _none(what: str) -> Callable[[_Context, FormField], _Fact]:
    def resolve(_: _Context, __: FormField) -> _Fact:
        return _Fact(None, missing=f"the profile has no {what}")

    return resolve


US_STATES = {
    "AL": "Alabama", "AK": "Alaska", "AZ": "Arizona", "AR": "Arkansas", "CA": "California",
    "CO": "Colorado", "CT": "Connecticut", "DE": "Delaware", "DC": "District of Columbia",
    "FL": "Florida", "GA": "Georgia", "HI": "Hawaii", "ID": "Idaho", "IL": "Illinois",
    "IN": "Indiana", "IA": "Iowa", "KS": "Kansas", "KY": "Kentucky", "LA": "Louisiana",
    "ME": "Maine", "MD": "Maryland", "MA": "Massachusetts", "MI": "Michigan", "MN": "Minnesota",
    "MS": "Mississippi", "MO": "Missouri", "MT": "Montana", "NE": "Nebraska", "NV": "Nevada",
    "NH": "New Hampshire", "NJ": "New Jersey", "NM": "New Mexico", "NY": "New York",
    "NC": "North Carolina", "ND": "North Dakota", "OH": "Ohio", "OK": "Oklahoma",
    "OR": "Oregon", "PA": "Pennsylvania", "RI": "Rhode Island", "SC": "South Carolina",
    "SD": "South Dakota", "TN": "Tennessee", "TX": "Texas", "UT": "Utah", "VT": "Vermont",
    "VA": "Virginia", "WA": "Washington", "WV": "West Virginia", "WI": "Wisconsin",
    "WY": "Wyoming", "PR": "Puerto Rico",
}  # fmt: skip


def _state(ctx: _Context, _: FormField) -> _Fact:
    # Dropdowns like Workday's spell the state out where the profile may say "OH".
    state = ctx.profile.address.state
    named = US_STATES.get(state.strip().upper())
    return _Fact(state, aliases=(named,) if named else ())


def _sponsorship(ctx: _Context, field: FormField) -> _Fact:
    auth = ctx.profile.work_authorization
    label = norm(field.label)
    now = _has(label, ("now", "currently", "today", "at this time"))
    future = _has(label, ("future", "later", "eventually"))
    if future and not now:
        return _Fact(auth.needs_sponsorship_future)
    if now and not future:
        return _Fact(auth.needs_sponsorship_now)
    return _Fact(auth.needs_sponsorship_now or auth.needs_sponsorship_future)


_AMOUNT = r"\$\s?\d[\d,]*(?:\.\d+)?\s?[kK]?"
_PAY_RANGE = re.compile(
    rf"(?P<low>{_AMOUNT})\s*(?:-|\u2013|\u2014|to)\s*(?P<high>{_AMOUNT}|\d[\d,]*(?:\.\d+)?\s?[kK]?)"
    r"(?P<per>\s*(?:/|per|an|a)\s*(?:hour|hr|year|yr))?",
    re.IGNORECASE,
)


def posted_pay_range(description: str) -> str | None:
    match = _PAY_RANGE.search(description)
    if match is None:
        return None
    low, high = match["low"].strip(), match["high"].strip()
    high = high if high.startswith("$") else f"${high}"
    per = (match["per"] or "").strip()
    return f"{low} - {high}{'' if not per or per.startswith('/') else ' '}{per}"


def _salary(ctx: _Context, _: FormField) -> _Fact:
    pay = ctx.profile.salary_expectation
    if pay is None:
        # Left for the person, but with the posting's own range beside it to decide from.
        posted = ctx.job and posted_pay_range(ctx.job.description)
        note = f"; the posting lists {posted}" if posted else ""
        return _Fact(None, missing=f"the profile has no salary expectation{note}")
    symbol = "$" if pay.currency == "USD" else f"{pay.currency} "
    return _Fact(f"{symbol}{pay.min:,} - {symbol}{pay.max:,}")


def _education(attr: str) -> Callable[[_Context, FormField], _Fact]:
    def resolve(ctx: _Context, field: FormField) -> _Fact:
        source: Source = "profile" if ctx.profile.education else "resume"
        value = getattr(ctx.education, attr, None) if ctx.education else None
        only_required = ctx.education and ctx.education.gpa_only_when_required
        if attr == "gpa" and only_required and not field.required:
            return _Fact(None, missing="the GPA is given only where it's required")
        if value is None:
            return _Fact(None, missing=f"neither the profile nor the resume gives a {attr}")
        if attr == "graduation" and field.kind != "date":
            value = str(value.year) if _has(norm(field.label), ("year",)) else f"{value:%B %Y}"
        # "B.S. in Computer Science" is "Bachelor's Degree" in a list of degree levels.
        if attr == "degree" and isinstance(value, str):
            return _Fact(value, source, aliases=degree_aliases(value))
        return _Fact(value, source)

    return resolve


def _current_job(attr: Literal["org", "role"]) -> Callable[[_Context, FormField], _Fact]:
    def resolve(ctx: _Context, _: FormField) -> _Fact:
        jobs = ctx.master.experience if ctx.master else []
        if not jobs:
            return _Fact(None, missing="the resume lists no experience")
        current = next((job for job in jobs if job.end.strip().lower() == "present"), None)
        if current is None:
            # The latest job ended, so naming it as current would be false.
            return _Fact(None, missing="the resume lists no current job")
        return _Fact(getattr(current, attr), "resume")

    return resolve


def _file(kind: Literal["resume", "cover_letter"]) -> Callable[[_Context, FormField], _Fact]:
    def resolve(ctx: _Context, _: FormField) -> _Fact:
        path = ctx.documents.resume if kind == "resume" else ctx.documents.cover_letter
        if path is None:
            return _Fact(None, missing=f"no {kind.replace('_', ' ')} for this application")
        return _Fact(FileRef(kind=kind, path=path))

    return resolve


def _link(attr: str) -> Callable[[_Context, FormField], _Fact]:
    def resolve(ctx: _Context, _: FormField) -> _Fact:
        url = getattr(ctx.profile.links, attr)
        return _Fact(url, missing=f"the profile has no {attr} link")

    return resolve


def _profile(
    get: Callable[[Profile], str | bool | date | None], what: str
) -> Callable[[_Context, FormField], _Fact]:
    def resolve(ctx: _Context, _: FormField) -> _Fact:
        return _Fact(get(ctx.profile), missing=f"the profile has no {what}")

    return resolve


@dataclass(frozen=True, slots=True)
class _Rule:
    phrases: tuple[str, ...]
    resolve: Callable[[_Context, FormField], _Fact]
    # Text facts would never match a dropdown's options, and "Email me about new jobs" style
    # checkboxes would otherwise be read as the email question.
    choices: bool = False
    # Whole label only, for words like "state" that turn up inside unrelated questions.
    exact: bool = False
    # Contact details only answer a label that is the question itself, not a long one that
    # merely mentions them ("...you must have had an LM email address or badge").
    short: bool = False
    kinds: frozenset[str] = frozenset()


# First match wins, so the more specific phrasings come before the ones they contain.
RULES: tuple[_Rule, ...] = (
    _Rule(("cover letter",), _file("cover_letter"), kinds=frozenset({"file"})),
    _Rule(("resume", "cv", "curriculum vitae"), _file("resume"), kinds=frozenset({"file"})),
    _Rule(
        ("preferred name", "preferred first name", "nickname", "name you go by"),
        _profile(lambda p: p.preferred_name or p.legal_name.first, "preferred name"),
        short=True,
    ),
    _Rule(("middle name",), _profile(lambda p: p.legal_name.middle, "middle name"), short=True),
    _Rule(
        ("first name", "given name", "forename"),
        _profile(lambda p: p.legal_name.first, "name"),
        short=True,
    ),
    _Rule(
        ("last name", "surname", "family name"),
        _profile(lambda p: p.legal_name.last, "name"),
        short=True,
    ),
    _Rule(
        ("name", "full name", "legal name", "full legal name", "your name"),
        _profile(lambda p: p.full_name, "name"),
        exact=True,
    ),
    _Rule(("email", "e mail", "email address"), _profile(lambda p: p.email, "email"), short=True),
    # The phone's other boxes come before the number, which they'd otherwise all be read as.
    _Rule(("extension", "phone extension"), _none("phone extension"), short=True),
    _Rule(
        ("country phone code", "phone country code", "country code", "dialing code"),
        _country,
        choices=True,
        short=True,
    ),
    _Rule(("phone device type", "phone type", "device type"), _mobile, choices=True, short=True),
    _Rule(
        ("phone", "phone number", "mobile", "cell", "telephone"),
        _profile(lambda p: p.phone, "phone"),
        short=True,
    ),
    _Rule(("linkedin",), _link("linkedin"), short=True),
    _Rule(("github",), _link("github"), short=True),
    _Rule(("portfolio", "website", "personal site", "blog"), _link("portfolio"), short=True),
    _Rule(
        ("sponsorship", "sponsor", "require a visa", "h 1b", "h1b"),
        _sponsorship,
        choices=True,
    ),
    _Rule(
        (
            "authorized to work",
            "authorised to work",
            "eligible to work",
            "legally authorized",
            "legally permitted to work",
            "work authorization",
            "right to work",
        ),
        _profile(lambda p: p.work_authorization.authorized_us, "work authorization"),
        choices=True,
    ),
    _Rule(("relocate", "relocation"), _profile(lambda p: p.willing_to_relocate, ""), choices=True),
    _Rule(
        ("start date", "earliest start", "when can you start", "available to start"),
        _profile(lambda p: p.earliest_start, "earliest start date"),
    ),
    _Rule(("salary", "compensation", "pay expectation", "desired pay"), _salary),
    _Rule(
        ("location", "current location", "where are you located", "city and state"),
        _profile(lambda p: f"{p.address.city}, {p.address.state}", "location"),
        short=True,
    ),
    _Rule(
        ("street address", "address line 1", "mailing address", "home address"),
        _profile(lambda p: p.address.street, "street address"),
        short=True,
    ),
    _Rule(("address",), _profile(lambda p: p.address.street, "street address"), exact=True),
    _Rule(("city", "town"), _profile(lambda p: p.address.city, "city"), exact=True),
    _Rule(
        ("state", "province", "state province", "state or province", "region"),
        _state,
        choices=True,
        exact=True,
    ),
    _Rule(
        ("zip", "zip code", "postal code", "postcode"),
        _profile(lambda p: p.address.zip, "zip code"),
        short=True,
    ),
    _Rule(("country", "country of residence"), _country, choices=True),
    _Rule(
        ("graduation", "grad date", "graduation date", "expected graduation"),
        _education("graduation"),
    ),
    _Rule(("gpa", "grade point average"), _education("gpa")),
    _Rule(
        ("major", "field of study", "discipline", "area of study", "specialization"),
        _education("major"),
    ),
    # IBM: "Attended university or higher education degree program?", Yes or No.
    _Rule(
        ("attended university", "attended college", "attended a university"),
        lambda ctx, _: _Fact(True) if ctx.education else _Fact(None, missing="no education"),
        choices=True,
    ),
    # IBM: "Please select the university or higher-education institution where you ... degree".
    _Rule(
        ("higher education institution", "institution where you"),
        _education("school"),
        choices=True,
    ),
    _Rule(("degree",), _education("degree"), choices=True),
    _Rule(("school", "university", "college", "institution"), _education("school"), choices=True),
    _Rule(
        ("current company", "current employer", "most recent employer"),
        _current_job("org"),
    ),
    _Rule(("current title", "current role", "current job title"), _current_job("role")),
)

_DECLINE = (
    "decline",
    "don t wish",
    "do not wish",
    "prefer not",
    "not to answer",
    "do not want to answer",
    "choose not",
    "not to disclose",
    "rather not",
)
# Per answer: phrases that pick the option, and words that rule it out ("I am not a protected
# veteran" contains "protected veteran").
_EEO_OPTIONS: dict[str, dict[str, tuple[tuple[str, ...], tuple[str, ...]]]] = {
    "gender": {
        "male": (("male", "man"), ()),
        "female": (("female", "woman"), ()),
        "non_binary": (("non binary", "nonbinary", "genderqueer"), ()),
    },
    # Yes/No, or IBM's "Ethnicity: Hispanic / Non-Hispanic".
    "hispanic_latino": {
        "yes": (("yes", "hispanic", "latino", "hispanic or latino"), ("non", "not")),
        "no": (("no", "non hispanic", "not hispanic", "not hispanic or latino"), ()),
    },
    "race": {
        "american_indian": (("american indian", "alaska native"), ()),
        "asian": (("asian",), ()),
        "black": (("black", "african american"), ()),
        # OFCCP lists say "Asian (Not Hispanic or Latino)" and so on for every other race.
        "hispanic": (("hispanic or latino", "hispanic", "latino"), ("not",)),
        "pacific_islander": (("pacific islander", "native hawaiian"), ()),
        "white": (("white",), ()),
        "two_or_more": (("two or more",), ()),
    },
    "veteran": {
        # "I identify as a veteran, just not a protected veteran" is a veteran all the same.
        "not_veteran": (
            ("not a protected veteran", "not a veteran", "i am not", "non veteran"),
            ("identify as",),
        ),
        "protected_veteran": (("protected veteran", "identify as one or more"), ("not",)),
    },
    "disability": {"yes": (("yes",), ()), "no": (("no",), ())},
}
_ASKS_VETERAN = ("are you a veteran", "are you a protected veteran")
_EEO_QUESTIONS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("gender", ("gender", "sex", "gender identity")),
    ("hispanic_latino", ("hispanic", "latino", "latinx")),
    ("race", ("race", "ethnicity", "racial")),
    ("veteran", ("veteran", "military")),
    ("disability", ("disability", "disabled")),
)


def _eeo_answer(field: FormField, profile: Profile) -> Answer | Unanswered | None:
    label = norm(field.label)
    attr = next((a for a, phrases in _EEO_QUESTIONS if _has(label, phrases)), None)
    if attr is None or not field.is_choice:
        return None
    # "Ethnicity" offering only Hispanic and Non-Hispanic asks the Hispanic question.
    # Lever adds "I do not wish to disclose", which doesn't change what it's asking.
    offered = [norm(o) for o in field.options if not _has(norm(o), _DECLINE)]
    races = [
        p
        for race, (phrases, _) in _EEO_OPTIONS["race"].items()
        if race != "hispanic"
        for p in phrases
    ]
    if (
        attr == "race"
        and offered
        and all(_has(o, ("hispanic", "latino")) and not _has(o, races) for o in offered)
    ):
        attr = "hispanic_latino"
    choice: str = getattr(profile.eeo, attr)
    options = _EEO_OPTIONS[attr]
    if attr == "veteran" and _has(label, _ASKS_VETERAN):
        # IBM asks "Are you a veteran?" and "Are you a protected veteran?" with Yes and No.
        options = {"not_veteran": (("no",), ()), "protected_veteran": (("yes",), ())}
    # "I am a spouse of someone who served in the U.S. Military", answered Yes or No, isn't the
    # veteran question: that one's options say "protected veteran" and the like.
    known = [p for phrases, _ in options.values() for p in phrases]
    if not any(_has(norm(o), known) for o in field.options):
        return None
    phrases, excluded = (_DECLINE, ()) if choice == "decline" else options[choice]
    fitting = [o for o in field.options if _has(norm(o), phrases) and not _has(norm(o), excluded)]
    option = next((o for o in fitting if norm(o) in phrases), fitting[0] if fitting else None)
    if option is None:
        return Unanswered(field_key=field.key, reason=f"no option matches eeo.{attr}={choice}")
    return Answer(
        field_key=field.key,
        value=[option] if field.kind == "checkbox" and len(field.options) > 1 else option,
        source="profile" if attr in profile.eeo.model_fields_set else "default",
        confidence=DETERMINISTIC_CONFIDENCE,
        rationale=f"eeo.{attr} is {choice}",
    )


def _as_text(value: str | bool | date, field: FormField) -> str:
    if isinstance(value, bool):
        return "Yes" if value else "No"
    if isinstance(value, date):
        return (
            value.isoformat() if field.kind == "date" else f"{value:%B} {value.day}, {value.year}"
        )
    return value


_PLACEHOLDERS = ("", "select", "select one", "please select", "choose one")
# "Please provide a phone number where we can reach you" is ten words.
_SHORT_LABEL_WORDS = 10


def _yes_or_no(field: FormField) -> bool:
    options = {norm(o) for o in field.options} - set(_PLACEHOLDERS)
    return field.is_choice and options == {"yes", "no"}


_ASKS_SOURCE = (
    "hear about",
    "how did you hear",
    "where did you hear",
    "how did you find",
    "where did you find",
    "where did you see",
    "how did you learn",
    "referral source",
    "job source",
    "recruitment source",
)
# How forms name each place Teky finds jobs, then the kind of site it is.
_SOURCE_NAMES: dict[str, tuple[str, ...]] = {
    "linkedin": ("LinkedIn", "Social Media", "Social Network", "Job Board"),
    "handshake": ("Handshake", "University/College", "College", "Job Board"),
    "indeed": ("Indeed", "Job Board"),
    "hiringcafe": ("Hiring Cafe", "HiringCafe", "Job Board"),
    "adzuna": ("Adzuna", "Job Board"),
}
_COMPANY_SITE = ("Company Website", "Company Career Site", "Careers Page", "Company Site")
_ATS_SOURCES = (
    "greenhouse",
    "lever",
    "ashby",
    "workday",
    "smartrecruiters",
    "icims",
    "successfactors",
    "taleo",
    "oracle",
)
_POPULAR = ("Indeed", "Glassdoor", "Job Board", "ZipRecruiter", "Handshake", *_COMPANY_SITE)


def _asks_source(field: FormField) -> bool:
    if not field.is_choice or field.kind == "checkbox" or _yes_or_no(field):
        return False
    # Eightfold's follow-up to "Social Media" is labelled only "Details"; its key says source.
    return _has(norm(field.label), _ASKS_SOURCE) or "source" in field.key.lower()


def source_answer(field: FormField, job: JobContext | None) -> Answer | None:
    """Where the job was found, which nothing hangs on: the board Teky saw it on, else
    LinkedIn, else the best-known job site the form lists."""
    if not _asks_source(field):
        return None
    seen = job.platforms[0] if job and job.platforms else None
    if seen in _SOURCE_NAMES:
        tiers = [(_SOURCE_NAMES[seen], f"the job was found on {_SOURCE_NAMES[seen][0]}")]
    elif seen in _ATS_SOURCES:
        tiers = [(_COMPANY_SITE, "the job was found on the company's careers site")]
    else:
        tiers = []
    tiers += [
        (_SOURCE_NAMES["linkedin"], "LinkedIn, as the usual place jobs are found"),
        (_POPULAR, "the best-known job site the form lists"),
    ]
    for names, why in tiers:
        if (option := pick_option(field.options, names)) is not None:
            return Answer(
                field_key=field.key,
                value=option,
                source="default",
                confidence=DETERMINISTIC_CONFIDENCE,
                rationale=why,
            )
    return None


def _applies(rule: _Rule, field: FormField) -> bool:
    if field.kind == "file" or rule.kinds:
        return field.kind in rule.kinds
    return rule.choices or not field.is_choice


def _rule_for(field: FormField) -> _Rule | None:
    label = norm(field.label)
    for rule in RULES:
        if not _applies(rule, field) or (rule.short and len(label.split()) > _SHORT_LABEL_WORDS):
            continue
        if (label in rule.phrases) if rule.exact else _has(label, rule.phrases):
            return rule
    return None


def deterministic_answer(
    field: FormField,
    profile: Profile,
    *,
    master: MasterResume | None = None,
    documents: Documents | None = None,
    job: JobContext | None = None,
) -> Answer | Unanswered | None:
    """None when no rule knows the question; Unanswered when one does but has nothing to say."""
    if (entry := entry_answer(field, profile, master)) is not None:
        return entry
    if eeo := _eeo_answer(field, profile):
        return eeo
    rule = _rule_for(field)
    if rule is None:
        return None
    ctx = _Context(
        profile, resolve_education(profile, master), master, documents or Documents(), job
    )
    fact = rule.resolve(ctx, field)
    if isinstance(fact.value, str | date) and _yes_or_no(field):
        # "Will you graduate within 12 months?" mentions a degree, but a degree's name can't
        # answer it. Left for the saved answers or the model.
        return None
    if fact.value is None:
        return Unanswered(field_key=field.key, reason=fact.missing or "no value in the profile")
    return _fact_answer(field, rule, fact.value, fact)


def _fact_answer(
    field: FormField, rule: _Rule, value: str | bool | date | FileRef, fact: _Fact
) -> Answer | Unanswered:
    if isinstance(value, FileRef):
        return Answer(
            field_key=field.key,
            value=value,
            source=fact.source,
            confidence=1.0,
            rationale=f"the application's {value.kind.replace('_', ' ')}",
        )
    text = _as_text(value, field)
    chosen: str | list[str] = text
    if field.is_choice:
        # A yes/no fact only answers a plain Yes or No. "No, but I will need sponsorship later"
        # says something else, and which one fits is the person's call.
        option = (
            next((o for o in field.options if norm(o) == norm(text)), None)
            if isinstance(value, bool)
            else pick_option(field.options, [text, *fact.aliases])
        )
        if option is None:
            return Unanswered(field_key=field.key, reason=f"{text!r} is not one of the options")
        chosen = [option] if field.kind == "checkbox" else option
    return Answer(
        field_key=field.key,
        value=chosen,
        source=fact.source,
        confidence=DETERMINISTIC_CONFIDENCE,
        rationale=f"matched {rule.phrases[0]!r}",
    )


def bank_answer(field: FormField, bank: Sequence[BankAnswer]) -> Answer | None:
    label = norm(field.label)
    scored = [
        (fuzz.token_set_ratio(norm(pattern), label), entry)
        for entry in bank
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
        rationale=f"saved answer for {entry.patterns[0]!r}",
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
certification, a referral, a past salary, a security clearance), set value to \
"{NEEDS_HUMAN}". Never guess at those.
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
    facts = profile.model_dump(mode="json", exclude={"eeo", "answer_bank", "education"})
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


async def map_answers(
    fields: Sequence[FormField],
    profile: Profile,
    *,
    master: MasterResume | None = None,
    documents: Documents | None = None,
    job: JobContext | None = None,
    llm: LLM | None = None,
    model: str = "",
) -> AnswerSheet:
    """Profile and resume facts first, then saved answers, then where the job was found, and
    the LLM only for what's left."""
    results: dict[str, Answer | Unanswered] = {}
    leftover: list[FormField] = []
    for field in fields:
        result = deterministic_answer(field, profile, master=master, documents=documents, job=job)
        if result is None:
            result = bank_answer(field, profile.answer_bank) or source_answer(field, job)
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
