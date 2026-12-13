import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import date
from typing import NamedTuple

from teky.apply.answers.bank import bank_answer
from teky.apply.answers.eeo import _eeo_answer
from teky.apply.answers.experience import years_answer
from teky.apply.answers.facts import (
    _AGREEMENT_LIMITS,
    _UNRESTRICTED,
    _clearance_held,
    _Context,
    _country,
    _current_job,
    _education,
    _Fact,
    _file,
    _link,
    _mobile,
    _none,
    _profile,
    _sponsorship,
    _start_lead,
    _state,
    _without,
    _work_authorization,
    _yes_or_no,
)
from teky.apply.answers.questionnaire import YES_NO, asked_each_time, saved_answer
from teky.apply.answers.salary import PAY_WORDS, _salary
from teky.apply.entries import entry_answer
from teky.apply.form import TEXT_KINDS, FormField
from teky.apply.profile import Profile, resolve_education
from teky.apply.sheet import (
    DETERMINISTIC_CONFIDENCE,
    SHORT_LABEL_WORDS,
    Answer,
    Documents,
    FileRef,
    JobContext,
    Source,
    Unanswered,
    equal_option,
    is_placeholder,
    norm,
    pick_option,
)
from teky.apply.sheet import has as _has
from teky.ats.resolver import one_city, states_border, us_state
from teky.resume.models import MasterResume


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
    # With nothing to say, pass the field on to the saved answers and the model instead of
    # stopping it as unanswered.
    optional: bool = False
    # His own contact and location details: never the answer to a label that names someone else
    # ("Most recent employer phone number").
    own: bool = False
    # Details a label can ask for in place of what the phrases name ("Current employer address").
    unless: tuple[str, ...] = ()
    # Phrases naming his own side that don't count towards `unless` ("new employer").
    his_side: tuple[str, ...] = ()
    # Like `unless`, but read outside any parenthesised aside.
    unless_outside: tuple[str, ...] = ()
    # Labels the phrases match that ask something else, when a word list can't say which.
    skip: Callable[[str], bool] | None = None


# Phrases where the other party is the one reaching him, so his own details are the answer.
_REACHES_HIM = (
    "reach you",
    "contact you",
    "call you",
    "text you",
    "email you",
    "get in touch with you",
    "get hold of you",
)
# The part of _OTHER_PARTY whose own contact details a form asks for, even when it says "you".
_THIRD_PARTY = (
    "supervisor",
    "supervisors",
    "reference",
    "references",
    "manager",
    "managers",
    "referee",
    "referees",
    "referrer",
    "referral",
    "referring",
    "referred",
    "emergency",
    "parent",
    "guardian",
    "spouse",
)
_HIRING_MANAGER = ("hiring manager", "hiring managers")
# A party word that owns the detail ("Recruiter email, so we can contact you").
_PARTYS_DETAIL = re.compile(
    r"\b(?:recruiter|employer|company|manager|agency)s?(?: s)? "
    r"(?:phone|telephone|email|e mail|address|linkedin|website)\b"
)
_OTHER_PARTY = (
    "employer",
    "employers",
    "company",
    "supervisor",
    "supervisors",
    "manager",
    "managers",
    "reference",
    "references",
    "referee",
    "referees",
    "recruiter",
    "referrer",
    "referral",
    "referring",
    "referred",
    "emergency",
    "parent",
    "guardian",
    "spouse",
)
_DETAIL_WORDS = (
    "phone",
    "telephone",
    "email",
    "address",
    "city",
    "state",
    "zip",
    "country",
    "location",
    "website",
    "url",
    "fax",
    "extension",
)
_CURRENT_JOB_UNLESS = (
    *_DETAIL_WORDS,
    "supervisor",
    "manager",
    "contact",
    "reference",
    "start date",
)
# Trailing marks that don't change what a whole-label rule is asking. One star per repeat:
# a nested `[*✱]+` backtracks exponentially on a run of stars followed by more text.
_QUALIFIER = re.compile(
    r"(?:\s*(?:[*✱]|\((?:required|optional|if applicable|if any)\)))+\s*$", re.IGNORECASE
)
_START_PHRASES = ("start date", "earliest start", "when can you start", "available to start")
# A start date or current job asked about someone else's side of it.
_EMPLOYER_SIDE = ("employer", "employers", "supervisor", "supervisors", "manager", "managers")
# A place he'd like to work or would rather not is a preference, never his home city.
_LOCATION_WISH = (
    "prefer",
    "preferred",
    "preference",
    "preferences",
    "desired",
    "exclude",
    "excluded",
    "excluding",
    "exclusion",
    "applying to",
    "of interest",
    "ideal",
    "target",
    "avoid",
    "alternate",
    "alternative",
    "choice",
    "like to work",
    "want to work",
)
# "City and state (preferred)": an aside about the format, not what is asked.
_ASIDE = re.compile(r"\([^)]*\)")
# The employer he'd be starting with, so a start date that mentions it is still his own.
_NEW_EMPLOYER = (
    *_HIRING_MANAGER,
    "new employer",
    "future employer",
    "prospective employer",
)

_HIGH_SCHOOL = ("high school", "secondary school", "highschool")
# When he graduates, asked without the word "graduation" too ("what year do you graduate?").
# Never a bare "graduating": "Which university are you graduating from?" asks for the school.
_GRADUATION_WHEN = (
    "graduation year",
    "graduation date",
    "graduation month",
    "year of graduation",
    "date of graduation",
    "expected graduation",
    "intended graduation",
    "anticipated graduation",
    "grad year",
    "grad date",
    "graduating year",
    "year do you graduate",
    "year will you graduate",
    "when do you graduate",
    "when will you graduate",
)
# Another school's graduation: his one graduation date is the degree's, not theirs.
_NOT_BACHELOR_WORDS = (
    *_HIGH_SCHOOL,
    "hs",
    "master",
    "masters",
    "mba",
    "m b a",
    "ms",
    "m s",
    "msc",
    "phd",
    "ph d",
    "doctoral",
    "doctorate",
    "postgraduate",
    "graduate school",
    "graduate degree",
    "graduate program",
    "graduate studies",
)
_BACHELOR_WORDS = (
    "bs",
    "b s",
    "bsc",
    "ba",
    "b a",
    "bachelor",
    "bachelors",
    "bachelor s",
    "undergraduate",
    "undergrad",
)
_GRADUATE_SCHOOL = ("graduate school", "graduate program", "graduate studies", "postgraduate")
_SCHOOL_OR_DEGREE = (
    "degree",
    "degrees",
    "university",
    "universities",
    "college",
    "colleges",
    "school",
    "schools",
    "institution",
    "major",
    "field of study",
    "gpa",
    "grade point average",
)
# "College graduation" is the day itself; "University of graduation" asks for the school.
_GRADUATION_EVENT = tuple(f"{word} graduation" for word in _SCHOOL_OR_DEGREE)
_WHEN_WORDS = (
    "year",
    "date",
    "month",
    "when",
    "term",
    "semester",
    "quarter",
    "season",
    "timeline",
    "completion",
    "conferral",
    "conferred",
    "mm",
    "yy",
    "yyyy",
)


def _earliest(label: str, phrases: tuple[str, ...]) -> int:
    padded = f" {label} "
    found = [padded.find(f" {phrase} ") for phrase in phrases]
    return min((at for at in found if at >= 0), default=len(padded))


def _not_his_graduation(label: str) -> bool:
    # The first degree named decides: "Expected graduation date (BS/MS/PhD)" is his,
    # "Master's graduation date (BS/MS program)" isn't.
    return _earliest(label, _NOT_BACHELOR_WORDS) < _earliest(label, _BACHELOR_WORDS)


def _not_when_he_graduates(label: str) -> bool:
    if _not_his_graduation(label):
        return True
    # A school or degree asked before the word ("What degree will you receive upon graduation?")
    # or right after it ("Graduation University") belongs to its own rule; one further on
    # ("Graduation (Bachelor's degree)") only says which graduation.
    before, _, after = f" {_without(label, _GRADUATION_EVENT)} ".partition(" graduation ")
    named = _has(before.strip(), _SCHOOL_OR_DEGREE) or any(
        f" {after} ".startswith(f" {word} ") for word in _SCHOOL_OR_DEGREE
    )
    return named and not _has(label, (*_GRADUATION_WHEN, *_WHEN_WORDS))


def _not_his_school(label: str) -> bool:
    # Any graduate school, even "Undergraduate or Graduate School", is left to the saved
    # answers or the model: "(if different from undergraduate)" reads the other way.
    return _has(_without(label, ("recent graduate",)), _GRADUATE_SCHOOL)


def _graduation_option(ctx: _Context, field: FormField) -> _Fact:
    graduated = ctx.education.graduation if ctx.education else None
    if not field.is_choice or graduated is None:
        return _Fact(None, missing="neither the profile nor the resume gives a graduation")
    # Lists name it either way whatever the label says ("Expected graduation date": 2025, 2026).
    forms = [str(graduated.year), f"{graduated:%B %Y}"]
    if not _has(norm(field.label), ("year",)):
        forms.reverse()
    # "2027" is a year away from "2026" by one keystroke, so no near spelling is ever picked.
    option = equal_option(field.options, forms)
    if option is None:
        return _Fact(None, missing="his graduation is not one of the options")
    source: Source = "profile" if ctx.profile.education else "resume"
    return _Fact(option, source, exact=True)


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
    _Rule(
        ("email", "e mail", "email address"),
        _profile(lambda p: p.email, "email"),
        short=True,
        own=True,
    ),
    # The phone's other boxes come before the number, which they'd otherwise all be read as.
    _Rule(("extension", "phone extension"), _none("phone extension"), short=True, own=True),
    _Rule(
        (
            "country phone code",
            "country territory phone code",
            "country region phone code",
            "phone country code",
            "country code",
            "dialing code",
        ),
        _country,
        choices=True,
        short=True,
        own=True,
    ),
    _Rule(
        ("phone device type", "phone type", "device type"),
        _mobile,
        choices=True,
        short=True,
        own=True,
    ),
    _Rule(
        ("phone", "phone number", "mobile", "cell", "telephone"),
        _profile(lambda p: p.phone, "phone"),
        short=True,
        own=True,
    ),
    _Rule(("linkedin",), _link("linkedin"), short=True, own=True),
    _Rule(("github",), _link("github"), short=True, own=True),
    _Rule(
        ("portfolio", "website", "personal site", "blog"), _link("portfolio"), short=True, own=True
    ),
    _Rule(
        ("sponsorship", "sponsor", "require a visa", "h 1b", "h1b"),
        _sponsorship,
        choices=True,
    ),
    _Rule(("clearance",), _clearance_held, choices=True, optional=True),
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
        _work_authorization,
        choices=True,
        unless=_AGREEMENT_LIMITS,
        his_side=_UNRESTRICTED,
    ),
    _Rule(("relocate", "relocation"), _profile(lambda p: p.willing_to_relocate, ""), choices=True),
    _Rule(
        _START_PHRASES,
        _start_lead,
        choices=True,
        optional=True,
        unless=_EMPLOYER_SIDE,
        his_side=_NEW_EMPLOYER,
    ),
    _Rule(
        _START_PHRASES,
        _profile(lambda p: p.earliest_start, "earliest start date"),
        unless=_EMPLOYER_SIDE,
        his_side=_NEW_EMPLOYER,
    ),
    _Rule(PAY_WORDS, _salary, choices=True),
    _Rule(
        ("location", "current location", "where are you located", "city and state"),
        _profile(lambda p: f"{p.address.city}, {p.address.state}", "location"),
        short=True,
        own=True,
        unless_outside=_LOCATION_WISH,
    ),
    _Rule(
        ("street address", "address line 1", "mailing address", "home address"),
        _profile(lambda p: p.address.street, "street address"),
        short=True,
        own=True,
    ),
    _Rule(
        ("address",), _profile(lambda p: p.address.street, "street address"), exact=True, own=True
    ),
    _Rule(("city", "town"), _profile(lambda p: p.address.city, "city"), exact=True, own=True),
    _Rule(
        ("state", "province", "state province", "state or province", "region"),
        _state,
        choices=True,
        exact=True,
        own=True,
    ),
    _Rule(
        ("zip", "zip code", "postal code", "postcode"),
        _profile(lambda p: p.address.zip, "zip code"),
        short=True,
        own=True,
    ),
    _Rule(("country", "country of residence"), _country, choices=True, own=True),
    _Rule(
        ("graduation", *_GRADUATION_WHEN),
        _education("graduation"),
        skip=_not_when_he_graduates,
    ),
    # A list of years or dates: only the option that is his graduation, word for word. Anything
    # else goes on to the saved answers or the model, never to the degree or school rule below.
    _Rule(
        ("graduation", *_GRADUATION_WHEN),
        _graduation_option,
        choices=True,
        optional=True,
        skip=_not_his_graduation,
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
    _Rule(("degree",), _education("degree"), choices=True, unless=_GRADUATION_WHEN),
    # His high school and any graduate school aren't in the profile, so these never get his
    # university's name.
    _Rule(
        ("school", "university", "college", "institution"),
        _education("school"),
        choices=True,
        unless=(*_HIGH_SCHOOL, *_GRADUATION_WHEN),
        skip=_not_his_school,
    ),
    # These wordings allow a job that has ended, so the newest one answers when none is current.
    # Whole label only: "Why are you leaving your most recent role?" asks something else.
    _Rule(
        (
            "current or most recent employer",
            "current most recent employer",
            "current or most recent company",
            "current most recent company",
            "current company or most recent",
            "current employer or most recent",
            "most recent employer",
            "most recent employer name",
            "name of most recent employer",
            "most recent company",
            "most recent company name",
            "current or previous employer",
            "current or previous company",
        ),
        _current_job("org", or_latest=True),
        exact=True,
    ),
    _Rule(
        (
            "current or most recent job title",
            "current most recent job title",
            "current or most recent title",
            "current most recent title",
            "current or most recent role",
            "current most recent role",
            "current title or most recent",
            "current job title or most recent",
            "current role or most recent",
            "most recent job title",
            "most recent title",
            "most recent role",
            "current or previous job title",
            "current or previous title",
            "current or previous role",
        ),
        _current_job("role", or_latest=True),
        exact=True,
    ),
    _Rule(("current company", "current employer"), _current_job("org"), unless=_CURRENT_JOB_UNLESS),
    _Rule(
        ("current title", "current role", "current job title"),
        _current_job("role"),
        unless=_CURRENT_JOB_UNLESS,
    ),
)


def _as_text(value: str | bool | date, field: FormField) -> str:
    if isinstance(value, bool):
        return "Yes" if value else "No"
    if isinstance(value, date):
        return (
            value.isoformat() if field.kind == "date" else f"{value:%B} {value.day}, {value.year}"
        )
    return value


def _applies(rule: _Rule, field: FormField) -> bool:
    if field.kind == "file" or rule.kinds:
        return field.kind in rule.kinds
    return rule.choices or not field.is_choice


def _rules_for(field: FormField) -> Iterator[_Rule]:
    label = norm(field.label)
    whole = norm(_QUALIFIER.sub("", field.label))
    # A long question can mention a company in passing ("...the company can only hire in...").
    other_party = (
        len(label.split()) <= SHORT_LABEL_WORDS
        and _has(label, _OTHER_PARTY)
        and not (
            _has(label, _REACHES_HIM)
            and not _has(_without(label, _HIRING_MANAGER), _THIRD_PARTY)
            and not _PARTYS_DETAIL.search(label)
        )
    )
    for rule in RULES:
        if not _applies(rule, field) or (rule.short and len(label.split()) > SHORT_LABEL_WORDS):
            continue
        if rule.own and other_party:
            continue
        if rule.unless and _has(_without(label, rule.his_side), rule.unless):
            continue
        if rule.unless_outside and _has(norm(_ASIDE.sub(" ", field.label)), rule.unless_outside):
            continue
        if rule.skip and rule.skip(label):
            continue
        if (whole in rule.phrases) if rule.exact else _has(label, rule.phrases):
            yield rule


_AUXILIARIES = ("can", "do", "does", "are", "is", "will", "would", "have", "has", "did", "were")
_COUNTY_PLAIN = (
    "county",
    "county name",
    "county of residence",
    "home county",
    "residence county",
    "your county",
    "select your county",
    "state your county",
    "please state your county",
    "county parish",
)
_RESIDENCE_CUES = (
    "live",
    "lives",
    "living",
    "reside",
    "resides",
    "residing",
    "residence",
    "residential",
    "home address",
    "home county",
    "current address",
    "mailing address",
)
_JOB_WORDS = (
    "job",
    "position",
    "role",
    "office",
    "work",
    "working",
    "prefer",
    "preferred",
    "preference",
    "willing",
    "relocate",
    "assigned",
    "location",
    "located",
    "apply",
    "applying",
    "applied",
    "posting",
    "posted",
    "serve",
    "serves",
    "serving",
)
# Another time or another person's home: his saved county is where he lives now.
_OTHER_RESIDENCE = (
    "previous",
    "prior",
    "former",
    "past",
    "last",
    "will",
    "plan",
    "planning",
    "intend",
    "after",
    "future",
    "relocating",
    "relocation",
    "moving",
    "move",
    "spouse",
    "partner",
    "parent",
    "guardian",
    "emergency",
    "contact",
    "reference",
    "relative",
)
# The word right before "county" when the label asks for one: "which county", "your county".
_COUNTY_ASKERS = (
    "which",
    "what",
    "your",
    "select",
    "choose",
    "enter",
    "address",
    "home",
    "residence",
    "current",
)


_LIVING_VERBS = (
    "live",
    "lives",
    "living",
    "reside",
    "resides",
    "resided",
    "residing",
    "resident",
    "residents",
    "lived",
)

_MODALS = ("would", "does", "do", "will", "can", "could", "might")


def _is_essay_prompt(words: list[str]) -> bool:
    """ "Why...", "Tell us why..." or "How would...", never a factual "How long...", "Tell us how
    long/much time..." or "Tell us if...", which still asks whether he lives there."""
    if words[0] in ("why", "describe", "explain"):
        return True
    if words[0] == "tell":
        if "why" in words[1:3]:
            return True
        if "how" in words[1:3]:
            after = words[words.index("how", 1) + 1 :][:2]
            if after[:1] == ["much"]:
                return after[1:] != ["time"]
            return not (after and after[0] in ("long", "many"))
        return False
    return words[0] == "how" and len(words) > 1 and words[1] in _MODALS


def _asks_job_county(words: list[str]) -> bool:
    """ "Reside in the county you are applying to?": the job's county, so it stops rather than
    filling his own. The job words must come after "county" so an essay prompt that only
    mentions the county doesn't match."""
    if _is_essay_prompt(words):
        return False
    at = words.index("county")
    return (
        at >= 3
        and words[at - 1] == "the"
        and words[at - 2] in ("in", "within", "of")
        and words[at - 3] in _LIVING_VERBS
        and any(w in _JOB_WORDS for w in words[at + 1 :])
    )


def asks_county(field: FormField) -> bool:
    """A question that asks for a county, however long. Not one that only mentions a county
    ("Desired salary for this Fairview County role") or a combined "State/County" box."""
    label = norm(field.label)
    words = label.split()
    if "county" not in words or _yes_or_no(field):
        return False
    if _asks_job_county(words):
        return True
    if words[0] in _AUXILIARIES:
        return False
    if len(words) <= 4 and (_has(label, ("country", "province")) or _asks_for_state_too(label)):
        return False
    at = words.index("county")
    return (
        lives_in_county(field)
        or at == 0
        or _has(label, ("county of", "county name"))
        or words[at - 1] in _COUNTY_ASKERS
        # "The county where you reside ... for this position": his county, with the job in the
        # question too. The residence clause must follow "the county" so an essay that only
        # mentions it doesn't match.
        or (
            words[at - 1] == "the"
            and at + 1 < len(words)
            and words[at + 1] in ("where", "in", "you", "that", "which")
            and _has(" ".join(words[at + 1 : at + 6]), _RESIDENCE_CUES)
        )
        or (words[-1] == "county" and len(words) <= 4)
    )


def lives_in_county(field: FormField) -> bool:
    """Asks for the county he lives in now, so his saved county can answer it. A county for the
    job, the office, a preference, another time or another person is a different question."""
    label = norm(field.label)
    if "county" not in label.split():
        return False
    if label in _COUNTY_PLAIN:
        return True
    return (
        _has(label, _RESIDENCE_CUES)
        and not _has(label, _JOB_WORDS)
        and not _has(label, _OTHER_RESIDENCE)
    )


# Only a question whose whole answer is the county can take his saved one: not years, a yes/no
# or an address with other parts.
_NOT_JUST_COUNTY = (
    "year",
    "years",
    "month",
    "months",
    "length",
    "duration",
    "date",
    "when",
    "how long",
    "how many",
    "number of",
    "since",
    "yes no",
    "y n",
    "city",
    "zip",
    "postal",
    "street",
    "country",
    "province",
    "township",
    "municipality",
    "including",
)


def _asks_for_state_too(label: str) -> bool:
    # "State" next to the county is a second part of the answer; only the leading verb
    # ("Please state the county you live in") is not.
    words = label.split()
    for i, word in enumerate(words):
        if word != "state":
            continue
        verb = i == 0 or (i == 1 and words[0] == "please")
        if not (verb and i + 1 < len(words) and words[i + 1] in ("the", "your", "which", "what")):
            return True
    return False


def _answer_is_county(field: FormField) -> bool:
    label = norm(field.label)
    if _yes_or_no(field) or _has(label, _NOT_JUST_COUNTY) or _asks_for_state_too(label):
        return False
    if label in _COUNTY_PLAIN:
        return True
    # "County ...", "which county", "the county you live in". Anything else before it, such as a
    # named county ("Fairview County?") or "township and county", asks something else.
    words = label.split()
    at = words.index("county")
    if at == 0 or words[at - 1] in _COUNTY_ASKERS:
        return True
    # "The county you live in" asks for it; "Live in the county?" asks whether he does.
    after = words[at + 1] if at + 1 < len(words) else ""
    return words[at - 1] == "the" and after in ("where", "in", "you", "that", "which")


def _county_answer(
    field: FormField, profile: Profile, job: JobContext | None
) -> Answer | Unanswered:
    company = job.company if job else None
    strict = [e for e in profile.answer_bank if e.strict]
    if not lives_in_county(field):
        reason = "which county this asks for is yours to answer"
        if _asks_job_county(norm(field.label).split()):
            reason = "this asks about the job's county, not where he lives"
        # His answer to this exact wording, remembered in review, still applies.
        return bank_answer(field, strict, company) or Unanswered(field_key=field.key, reason=reason)
    if not _answer_is_county(field):
        return bank_answer(field, strict, company) or Unanswered(
            field_key=field.key, reason="this asks for more than the county he lives in"
        )
    # Only entries saved for his own county: the fuzzy match would let a saved "Country" or
    # "Preferred county" fill it.
    saved = []
    for entry in profile.answer_bank:
        own = [p for p in entry.patterns if lives_in_county(field.model_copy(update={"label": p}))]
        if own:
            saved.append(entry.model_copy(update={"patterns": own}))
    # A long wording is too far from a short saved "County" for the match, but is the same
    # question. An entry remembered from one exact wording still answers only that.
    plain = field.model_copy(update={"label": "County"})
    found = bank_answer(field, saved, company) or bank_answer(
        plain, [e for e in saved if not e.strict], company
    )
    if found:
        return found
    if field.is_choice:
        as_text = field.model_copy(update={"kind": "text", "options": []})
        plain_text = as_text.model_copy(update={"label": "County"})
        if bank_answer(as_text, saved, company) or bank_answer(
            plain_text, [e for e in saved if not e.strict], company
        ):
            return Unanswered(
                field_key=field.key, reason="his saved county isn't one of the options"
            )
    return Unanswered(field_key=field.key, reason="the profile has no county")


# Words that may sit around "cover letter" in a label that asks for nothing else.
_UPLOAD_FILLER = frozenset(
    {"upload", "attach", "your", "a", "an", "the", "optional", "pdf", "file", "document"}
    | {"please", "here"}
)


def asks_cover_letter_file(field: FormField) -> bool:
    """A file box for a cover letter and nothing else: any other word in the label ("and
    transcripts", "Resume/") means it may ask for more than the letter would cover."""
    if field.kind != "file":
        return False
    text = f" {norm(field.label)} "
    if " cover letter " not in text:
        return False
    rest = text.replace(" cover letter ", " ", 1).split()
    return all(word in _UPLOAD_FILLER for word in rest)


def deterministic_answer(
    field: FormField,
    profile: Profile,
    *,
    master: MasterResume | None = None,
    documents: Documents | None = None,
    job: JobContext | None = None,
    travel_ok: bool | None = None,
) -> Answer | Unanswered | None:
    """None when no rule knows the question; Unanswered when one does but has nothing to say."""
    if (entry := entry_answer(field, profile, master)) is not None:
        return entry
    company = job.company if job else None
    if known := (
        _eeo_answer(field, profile)
        or years_answer(field, master, profile.work_history, profile.answer_bank, company)
        or (_county_answer(field, profile, job) if asks_county(field) else None)
        or based_in_job_location_answer(field, profile, job)
        or travel_answer(field, travel_ok)
    ):
        return known
    ctx = _Context(
        profile, resolve_education(profile, master), master, documents or Documents(), job
    )
    for rule in _rules_for(field):
        fact = rule.resolve(ctx, field)
        if fact.value is None and rule.optional:
            # "...? This role requires a clearance." still belongs to the rule after this one.
            continue
        if isinstance(fact.value, str | date) and _yes_or_no(field):
            # "Will you graduate within 12 months?" mentions a degree, but a degree's name
            # can't answer it. Left for the saved answers or the model.
            return None
        if fact.value is None:
            return Unanswered(field_key=field.key, reason=fact.missing or "no value in the profile")
        return _fact_answer(field, rule, fact.value, fact)
    return None


_ONSITE_WORDS = ("onsite", "on site", "office", "in person", "commute", "commuting", "hybrid")
_REFUSING_WORDS = (
    "no",
    "not",
    "unable",
    "cannot",
    "without",
    "unwilling",
    "would not",
    "never",
    "decline",
    "prefer to stay",
)
# Relocating with help is a need the profile never states.
_NEEDING_WORDS = ("assistance", "package", "support", "stipend")
# norm() turns apostrophes into spaces, so every n't reads "couldn t", "haven t" and so on.
_CONTRACTED_NOT = re.compile(r"\b\w+n t\b")


def _refuses(option: str) -> bool:
    text = norm(option)
    return _has(text, _REFUSING_WORDS + _NEEDING_WORDS) or bool(_CONTRACTED_NOT.search(text))


def relocation_option_answer(field: FormField, profile: Profile) -> Answer | None:
    """An onsite question whose own options include relocating: "Open to relocation" says only
    what the profile does, where Yes or No would promise something it doesn't."""
    if not (field.is_choice and profile.willing_to_relocate):
        return None
    # His own say on onsite questions wins, even when its wording only loosely matches this one.
    if "onsite" in profile.ask_each_time or saved_answer(profile, "onsite"):
        return None
    label = norm(field.label)
    if not _has(label, _ONSITE_WORDS):
        return None
    # An office in his own city needs no move; saying he'd relocate would tell them he isn't local.
    if _has(label, (norm(profile.address.city),)):
        return None
    options = [o for o in field.options if "relocat" in norm(o) and not _refuses(o)]
    if len(options) != 1:
        return None
    option = options[0]
    return Answer(
        field_key=field.key,
        value=[option] if field.kind == "checkbox" else option,
        source="profile",
        confidence=DETERMINISTIC_CONFIDENCE,
        rationale="willing_to_relocate in the profile",
    )


# The residence phrase must take the job's place as its object in one sentence: "Are you located
# in the United States? ... the location of this role" asks about a country, not the posting.
# A plain "the location" needs the job named, and what follows mustn't make it his own place
# ("the location you provided", "on your resume") or a time zone ("the office location's").
_BASED_AT_JOB = re.compile(
    r"\byou(?: re| are| currently| now)* (?:based|located|living|residing|resident|live|reside)"
    r"(?: (?:in|at|near|within|around|out of|close to))? "
    r"(?:(?:this|that|our) (?:(?:listed|posted|job|office) )?location"
    r"|(?:the )?(?:listed|posted|job|office) location"
    r"|the location(?= of (?:this|the) (?:role|position|job)\b| in the job posting\b))"
    r"\b(?! s\b| you\b| your\b| on your\b| in your\b| time\b)"
)
_US_NAMES = frozenset({"us", "usa", "united states", "united states of america", "america"})
_TOO_BROAD = "the posting's location is too broad to say whether he's based there"


def _where_he_is_based_asked(label: str, original: str) -> str | None:
    """The rest of the sentence after the job's location, when the field asks if he's based
    there."""
    if "relocat" in label or _has(label, ("willing to move", "commute to")):
        return None
    for sentence in (norm(s) for s in re.split(r"[.?!]", original)):
        found = _BASED_AT_JOB.search(sentence)
        if found and " or " not in f" {sentence} ":
            return sentence[found.end() :]
    return None


def office_town(location: str | None) -> tuple[str, str | None, str | None] | None:
    """one_city, plus a bare "New York", which here means the city: a posting that gives only
    that for an office question almost always means Manhattan."""
    if location and norm(location) == "new york":
        return "new york", "new york", "us"
    return one_city(location)


class _BasedChoices(NamedTuple):
    here: str | None
    away: str | None
    # Only a Yes/No pair needs no saved onsite answer when the label never mentions the office.
    plain: bool


# Words that say only where he is: anything else in the clause is a further claim.
_BASED_WORDS = frozenset(
    [
        "i",
        "m",
        "am",
        "currently",
        "based",
        "located",
        "living",
        "in",
        "near",
        "this",
        "the",
        "listed",
        "location",
        "area",
        "city",
        "here",
    ]
)
_NOT_HERE = re.compile(
    r"(?:i m |i am |i )?(?:currently )?(?:not|no longer|don t|do not)(?: currently)? "
    r"(?:based|located|living|live)(?: here|(?: in| near) (?:this|the)(?: listed)? "
    r"(?:location|area|city))"
)
# What may follow "but": only that he'd move, nothing like sponsorship or a visa.
_WILLING_WORDS = frozenset(
    [
        "i",
        "m",
        "am",
        "would",
        "be",
        "willing",
        "open",
        "happy",
        "to",
        "relocate",
        "relocating",
        "for",
        "this",
        "the",
        "role",
    ]
)
# What may follow "and" after the Yes: where he is and the office, nothing else.
_ONSITE_CLAUSE_WORDS = _WILLING_WORDS | frozenset(
    [
        "able",
        "to",
        "work",
        "from",
        "in",
        "person",
        "office",
        "days",
        "per",
        "a",
        "week",
        "the",
        "this",
        "role",
        "location",
        "onsite",
        "on",
        "site",
        "commute",
        "commuting",
        "hybrid",
    ]
)
_LIMITING_WORDS = ("but", "only", "however", "except")
_MORE_CLAIMS = ("relocat", "sponsor", "visa")


def _says_only_here(option: str) -> bool:
    rest = norm(option).removeprefix("yes").strip()
    if _refuses(rest) or _has(rest, _LIMITING_WORDS) or any(w in rest for w in _MORE_CLAIMS):
        return False
    first, *more = rest.split(" and ")
    if not set(first.split()) <= _BASED_WORDS:
        return False
    # "...and authorized to work without sponsorship" would claim more than place and office.
    return all(
        _has(part, _ONSITE_WORDS)
        and all(w.isdigit() or w in _ONSITE_CLAUSE_WORDS for w in part.split())
        for part in more
    )


def _here_option(options: list[str]) -> str | None:
    found = [o for o in options if norm(o).split()[:1] == ["yes"]]
    if len(found) != 1 or not _says_only_here(found[0]):
        return None
    return found[0]


def _says_not_here(before: str) -> bool:
    # A bare "No, but open to relocating" says nothing about where he is, which is fine.
    rest = " ".join(before.split()[1:])
    return not rest or _NOT_HERE.fullmatch(rest) is not None


def _away_option(options: list[str]) -> str | None:
    found = []
    for option in options:
        text = norm(option)
        before, but, after = text.partition(" but ")
        if (
            text.split()[:1] == ["no"]
            and "relocat" in text
            and but
            and _says_not_here(before)
            and set(after.split()) <= _WILLING_WORDS
            and not _refuses(after)
        ):
            found.append(option)
    return found[0] if len(found) == 1 else None


def _based_choices(field: FormField) -> _BasedChoices | None:
    if not field.is_choice:
        return None
    yes = next((o for o in field.options if norm(o) == "yes"), None)
    no = next((o for o in field.options if norm(o) == "no"), None)
    if len(field.options) == 2 and yes and no:
        return _BasedChoices(yes, no, True)
    here, away = _here_option(field.options), _away_option(field.options)
    return _BasedChoices(here, away, False) if here or away else None


def _why_not_compared(field: FormField, profile: Profile, job: JobContext | None) -> str | None:
    company = job.company if job else None
    if "onsite" in profile.ask_each_time or asked_each_time(field.label, profile, company):
        return "you asked to answer this yourself each time"
    if _based_choices(field) is None:
        return "its choices aren't Yes/No or a based-here / willing-to-relocate pair"
    if us_state(profile.address.state) is None or norm(profile.address.country) not in _US_NAMES:
        return "your profile has no US state to compare the job's with"
    if job is None or office_town(job.location) is None:
        return _TOO_BROAD
    return None


def based_in_job_location_answer(
    field: FormField, profile: Profile, job: JobContext | None
) -> Answer | Unanswered | None:
    """ "Are you based in the listed location?" needs the posting's place, which only a single
    town can give. A country, a state, several offices or no location leaves it to him; the
    model never sees it, since it can't know the place either."""
    label = norm(field.label)
    rest = _where_he_is_based_asked(label, field.label)
    if rest is None:
        return None
    unknown = _why_not_compared(field, profile, job)
    place = office_town(job.location) if job else None
    options = _based_choices(field)
    my_state = us_state(profile.address.state)
    if unknown or job is None or place is None or options is None or my_state is None:
        return Unanswered(field_key=field.key, reason=unknown or _TOO_BROAD)
    city, region, country = place
    # A neighbouring state or Canada or Mexico can still be a commute away.
    differs = (country is not None and country not in {"us", "canada", "mexico"}) or (
        region is not None and region != my_state and not states_border(region, my_state)
    )
    local = region == my_state and city == norm(profile.address.city) and country in (None, "us")
    if not (local or differs):
        # Another town in his state, across a state line, or a town with no state: the metro
        # area is his to judge.
        return Unanswered(
            field_key=field.key,
            reason=f"{job.location!r} may or may not be near where he lives",
        )
    # Only the place was checked: "...and authorized to work without sponsorship" is more.
    if local and any(not _has(part, _ONSITE_WORDS) for part in rest.split(" and ")[1:]):
        return Unanswered(
            field_key=field.key, reason="it asks more than whether he's based in that town"
        )
    in_person = _has(label.replace("office location", " "), _ONSITE_WORDS)
    value = options.here if local else options.away
    # A sentence choice like "...able to work from the office" claims attendance itself.
    needs_onsite = local and (in_person or not options.plain)
    onsite = saved_answer(profile, "onsite")
    stop = None
    if needs_onsite and onsite != "Yes":
        stop = "whether you can be in the office those days is yours to answer"
    elif value is None:
        stop = "none of its choices says only what the profile does"
    elif not local and not options.plain and not profile.willing_to_relocate:
        stop = "you haven't said you'd relocate, and the other choices aren't yours to pick"
    elif not local and in_person and onsite == "No":
        # Offering to move for an office he said he can't come in to would read as a yes.
        stop = "you said you can't work from the office, so moving for it is yours to answer"
    if stop or value is None:
        return Unanswered(field_key=field.key, reason=stop or _TOO_BROAD)
    rationale = (
        f"job location {job.location!r} vs his city {profile.address.city}, {profile.address.state}"
    )
    if not local and not options.plain:
        rationale += "; willing_to_relocate in the profile"
    return Answer(
        field_key=field.key,
        value=[value] if field.kind == "checkbox" else value,
        source="profile",
        confidence=DETERMINISTIC_CONFIDENCE,
        rationale=rationale,
    )


# The whole question, so "any reason you would not be able to travel?", "travel and relocate"
# or "travel internationally" never take the general stance.
_PLAIN_TRAVEL = re.compile(
    r"(are|would) you (be )?(open|willing|able|comfortable|ok|okay) (to |with )?"
    r"travel(ing|ling)?( for (work|business|this role))?( if (needed|required))?"
)
# "Yes" to travelling says nothing about 50% of the time.
TRAVEL_AMOUNT = re.compile(r"\d|%|percent|how much|how often|up to")


def travel_answer(field: FormField, travel_ok: bool | None) -> Answer | Unanswered | None:
    """A plain "are you open to travel?" is answered from the stance he set in Settings and
    from nothing else: unset stops it rather than leaving it to saved answers or the model."""
    if not _PLAIN_TRAVEL.fullmatch(norm(field.label)) or TRAVEL_AMOUNT.search(
        f"{field.label} {field.help_text or ''}".lower()
    ):
        return None
    if travel_ok is None:
        return Unanswered(
            field_key=field.key,
            reason="you haven't said in Settings whether travel is fine",
        )
    # Workday's "Select One" sits beside Yes and No.
    options = [o for o in field.options if not is_placeholder(o)]
    yes = next((o for o in options if norm(o) == "yes"), None)
    no = next((o for o in options if norm(o) == "no"), None)
    if not field.is_choice or len(options) != 2 or yes is None or no is None:
        return Unanswered(field_key=field.key, reason="its choices aren't a plain Yes or No")
    value = yes if travel_ok else no
    return Answer(
        field_key=field.key,
        value=[value] if field.kind == "checkbox" else value,
        source="profile",
        confidence=DETERMINISTIC_CONFIDENCE,
        rationale="travel setting in preferences",
    )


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
    if fact.lazy_yes_no:
        # The rows are unread until the menu opens, so the fill checks they are just Yes and No.
        return Answer(
            field_key=field.key,
            value=text,
            source=fact.source,
            confidence=DETERMINISTIC_CONFIDENCE,
            rationale=f"matched {rule.phrases[0]!r}",
            exact_name=True,
            only_among=list(YES_NO),
        )
    if field.is_choice:
        # A yes/no fact only answers a plain Yes or No. "No, but I will need sponsorship later"
        # says something else, and which one fits is the person's call.
        if isinstance(value, bool):
            option = next((o for o in field.options if norm(o) == norm(text)), None)
        elif text in field.options:
            # Spelled as it is: "One month +" must not fall to "One month" once the + is dropped.
            option = text
        elif fact.exact:
            option = equal_option(field.options, [text, *fact.aliases])
        else:
            option = pick_option(field.options, [text, *fact.aliases])
        if option is None:
            return Unanswered(field_key=field.key, reason=f"{text!r} is not one of the options")
        chosen = [option] if field.kind == "checkbox" else option
    return Answer(
        field_key=field.key,
        value=chosen,
        source=fact.source,
        confidence=DETERMINISTIC_CONFIDENCE,
        rationale=f"matched {rule.phrases[0]!r}",
        # A search box that shows nothing until typed into may know the answer only by one.
        aliases=[a for a in fact.aliases if a != text]
        if fact.exact
        or field.kind in TEXT_KINDS
        or (field.kind == "combobox" and not field.options)
        else [],
        exact_name=fact.exact,
    )
