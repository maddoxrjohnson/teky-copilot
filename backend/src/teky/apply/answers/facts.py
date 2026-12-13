import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Literal

from teky.apply.entries import (
    degree_aliases,
    degree_option,
    first_school_names,
    held_jobs,
)
from teky.apply.form import FormField
from teky.apply.profile import Profile, ProfileEducation, WorkAuthorization
from teky.apply.sheet import (
    Documents,
    FileRef,
    JobContext,
    Source,
    is_placeholder,
    name_key,
    norm,
)
from teky.apply.sheet import has as _has
from teky.ats.resolver import FOREIGN_COUNTRY_NAMES
from teky.resume.models import MasterResume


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
    # The value must match an option word for word, never by a near spelling.
    exact: bool = False
    # A dropdown with unread rows: the fill checks the menu is just Yes and No before picking.
    lazy_yes_no: bool = False


_US = ("United States", "United States of America", "USA", "US")


def _country(ctx: _Context, _: FormField) -> _Fact:
    country = ctx.profile.address.country
    return _Fact(country, aliases=_US if country in _US else ())


def _mobile(_: _Context, __: FormField) -> _Fact:
    # The number in the profile is the one Teky gives everywhere; it's taken to be a cell.
    return _Fact(
        "Mobile",
        aliases=(
            "Cell",
            "Mobile Phone",
            "Cell Phone",
            "Personal Mobile",
            "Personal Cell",
            "Cellular",
        ),
    )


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
    if _names_other_country(field.label):
        return _Fact(None, missing=_ONLY_US_AUTH)
    auth = ctx.profile.work_authorization
    if field.is_choice and not {"yes", "no"} & {norm(o) for o in field.options}:
        return _sponsorship_statement(auth, field)
    label = norm(field.label)
    now = _has(label, ("now", "currently", "today", "at this time"))
    future = _has(label, _LATER)
    if future and not now:
        needs = auth.needs_sponsorship_future
    elif now and not future:
        needs = auth.needs_sponsorship_now
    else:
        needs = auth.needs_sponsorship_now or auth.needs_sponsorship_future
    # A negation the clauses below can't read ("will not now or in the future require") stops
    # rather than fall to the plain answer, which would read it backwards.
    if _has(label, _AUTHORIZED_WORDS + _ABLE_WORDS) and _NEGATED_SPONSORSHIP.search(label):
        # "Authorized to work without sponsorship?" asks the inverse: Yes means none is needed.
        clause = _WITHOUT_SPONSORSHIP.search(label) or _AND_NO_SPONSORSHIP.search(label)
        rest = _AND_NO_SPONSORSHIP.sub(" ", _WITHOUT_SPONSORSHIP.sub(" ", label))
        if (
            not clause
            or _ASKS_NEED & set(rest.split())
            or _has(_without(rest, _UNRESTRICTED), _NOT_FREE_WORDS)
            # "Candidates on OPT should answer No" or "after OPT ends" is about a status the
            # profile doesn't state.
            or _names_status(rest)
            # "If you are authorized and don't require sponsorship, select No" flips the answer.
            or _PICKS_ANSWER.search(rest)
        ):
            return _Fact(None, missing="whether this asks if you need sponsorship is unclear")
        # Needing sponsorship today rules out "will you remain authorized without it" too.
        return _Fact(auth.authorized_us and not (needs or auth.needs_sponsorship_now))
    return _Fact(needs)


# "Now or at any time" and "will you continue to be" ask about later too.
_LATER = (
    "future",
    "later",
    "eventually",
    "ever",
    "any time",
    "going forward",
    "continue",
    "remain",
    "ongoing",
)
# "Need" only as "the need for", never "or need sponsorship", which asks the other way round.
_WITHOUT_SPONSORSHIP = re.compile(
    r"\bwithout(?: (?:(?:the|a|any) need|need for|the|a|any|needing|for|requiring|visa|company"
    r"|employer|employment|immigration|restriction|restrictions|or))* sponsorship\b"
)
# "Eligible to work and will not require sponsorship?" asks the same inverse as "without".
_AND_NO_SPONSORSHIP = re.compile(
    r"\band (?:will not|won t|do not|don t|does not|will never|never) (?:require|need)"
    r"(?: (?:any|visa|company|employer|employment|immigration))* sponsorship\b"
)
_NEGATED_SPONSORSHIP = re.compile(r"\b(?:without|not|t|never|no|cannot|unable)\b.*\bsponsor")
_PICKS_ANSWER = re.compile(r"\b(?:select|answer|choose|pick|mark|check)\b.*\b(?:yes|no)\b")
# Ways to ask "may you work" that aren't the authorization words; the guards below still apply.
_ABLE_WORDS = ("authorization", "authorisation", "able to", "allowed to", "can you work")
# Outside the "without ... sponsorship" clause, these turn it back into "will you need it?" or
# "wouldn't you be able to?"; "t" is what norm() leaves of "won't" and "wouldn't".
_ASKS_NEED = frozenset(
    [
        "require",
        "requiring",
        "need",
        "needs",
        "needing",
        "sponsor",
        "sponsorship",
        "visa",
        "not",
        "t",
        "never",
        "cannot",
        "unable",
        "longer",
        "but",
    ]
)


# A non-compete asks whether an agreement "restricts your right to work for" the company, which
# is his saved non_compete answer, not his work authorization; so is "any restrictions on your
# right to work", which a Yes would answer backwards. Leave such questions to a human.
_AGREEMENT_LIMITS = (
    "agreement",
    "agreements",
    "restrict",
    "restricts",
    "restricted",
    "restricting",
    "restriction",
    "restrictions",
    "restrictive",
    "limit",
    "limits",
    "prevent",
    "prevents",
    "obligation",
    "obligations",
    "covenant",
    "covenants",
    "non compete",
    "noncompete",
    "non competition",
    "non solicit",
    "non solicitation",
)
# Limits on working "without sponsorship" turn the inverse question around again; a person reads
# those. "Limited" stays out of the work-auth rule: "not on a time-limited visa" is a real ask.
_NOT_FREE_WORDS = (
    *_AGREEMENT_LIMITS,
    "limited",
    "limitation",
    "limitations",
    "preventing",
    "anything",
)
# Genuine authorization questions ask whether he may work "without restriction".
_UNRESTRICTED = (
    "without restriction",
    "without restrictions",
    "without any restriction",
    "without any restrictions",
)


def _without(label: str, phrases: tuple[str, ...]) -> str:
    padded = f" {label} "
    for phrase in phrases:
        padded = padded.replace(f" {phrase} ", " ")
    return padded.strip()


# What "No, I do not require sponsorship to work in the country where this role is located"
# adds to the sponsorship phrase. Anything else ("at this time", "for now") leaves it for him.
_ROLE_WORDS = frozenset(
    ["where", "role", "position", "job", "located", "based", "is", "the", "this", "country"]
)


def _denies_sponsorship(option: str) -> bool:
    text = norm(option)
    rest = _NO_SPONSORSHIP.sub(" ", text)
    words = rest.split()
    return (
        rest != text
        and "but" not in text.split()
        and words[:1] == ["no"]
        and set(words[1:]) <= (_PLAIN_WORDS - {"yes", "currently"}) | _ROLE_WORDS
        # "in any country" claims more than the US-only profile says.
        and all(words[i - 1] in ("this", "the") for i, w in enumerate(words) if w == "country")
    )


def _sponsorship_statement(auth: WorkAuthorization, field: FormField) -> _Fact:
    # Only the "no" sentence is a profile fact, and only when no tense ever needs sponsorship.
    options = [o for o in field.options if not is_placeholder(o)]
    free = auth.authorized_us and not (auth.needs_sponsorship_now or auth.needs_sponsorship_future)
    picks = [o for o in options if _denies_sponsorship(o)] if free else []
    if len(picks) == 1 and not any(_names_status(o) for o in options):
        return _Fact(picks[0])
    return _Fact(None, missing="which sponsorship option fits is yours to pick")


_AUTHORIZED_WORDS = ("authorized", "authorised", "eligible", "legally permitted", "right to work")
# "...and will not require visa sponsorship now or in the future". Only these words may sit in
# between, so "without restriction and require sponsorship" or "at this time" never pass.
_NO_SPONSORSHIP = re.compile(
    r"\b(?:do not|don t|does not|will not|won t|will never|never|without)"
    r"(?: (?:require|requiring|need|needing|any|visa|employer|employment|immigration|work))*"
    r" sponsorship(?: now or in the future| now or at any time| in the future| ever)?\b"
)
# Every other word of a picked statement comes from here: what "authorized to work in the US
# for any employer" says and nothing more. A status (L-2, F1, naturalized), a time limit
# ("for now", "12 months") or another country leaves the option for him.
_PLAIN_WORDS = frozenset(
    [
        "yes",
        "i",
        "am",
        "m",
        "a",
        "an",
        "the",
        "this",
        "legally",
        "lawfully",
        "currently",
        "fully",
        "authorized",
        "authorised",
        "eligible",
        "permitted",
        "have",
        "right",
        "to",
        "work",
        "in",
        "within",
        "for",
        "any",
        "employer",
        "and",
        "country",
        "united",
        "states",
        "of",
        "america",
        "us",
        "u",
        "s",
        "usa",
        "without",
        "restriction",
        "restrictions",
    ]
)
_STATUS_WORDS = (
    "citizen",
    "citizenship",
    "national",
    "naturalized",
    "permanent resident",
    "lpr",
    "green card",
    "visa",
    "ead",
    "opt",
    "cpt",
    "tn",
    "tps",
    "stem",
    "daca",
    "asylee",
    "refugee",
)
# F-1, H-1B, H1-B, L-2, J1, O-1, E-3... as norm() leaves them.
_VISA_CODE = re.compile(r"\b[efhjlo] ?\d{1,2} ?[a-z]?\b")
_ONLY_US_AUTH = (
    "the profile records US work authorization only; whether he can work in another country "
    "is his to answer"
)
# Places the posting-location map leaves out, regions and the words for a country's people
# ("Canadian work authorization"). Georgia stays out: it is a US state too.
_OTHER_PLACES = (
    "britain", "holland", "malta", "cyprus", "russia", "belarus", "moldova", "armenia",
    "kazakhstan", "peru", "ecuador", "venezuela", "bolivia", "paraguay", "panama", "guatemala",
    "honduras", "el salvador", "nicaragua", "dominican republic", "jamaica", "ghana", "ethiopia",
    "tanzania", "uganda", "rwanda", "tunisia", "algeria", "senegal", "jordan", "lebanon",
    "kuwait", "bahrain", "oman", "nepal", "cambodia",
    "eu", "european union", "europe", "european", "european economic area", "eea", "schengen",
    "emea", "apac", "latam", "middle east", "nordic", "nordics", "scandinavia", "asia", "africa",
    "south america", "latin america",
    "canadian", "british", "german", "irish", "indian", "australian", "dutch", "french",
    "spanish", "polish", "mexican", "israeli", "swiss", "hungarian", "brazilian", "italian",
    "portuguese", "swedish",
)  # fmt: skip
_US_STATE_NAME = re.compile(r"\b(?:" + "|".join(norm(name) for name in US_STATES.values()) + r")\b")


def _names_other_country(text: str) -> bool:
    # "New Mexico" is a state, not Mexico.
    text = _US_STATE_NAME.sub(" ", norm(text))
    return _has(text, (*FOREIGN_COUNTRY_NAMES, *_OTHER_PLACES))


def _names_status(option: str) -> bool:
    # "I will require visa sponsorship" asks about sponsorship, not a status held.
    text = _NO_SPONSORSHIP.sub(" ", norm(option)).replace("visa sponsorship", "sponsorship")
    return (
        _has(text, _STATUS_WORDS)
        or _names_other_country(text)
        or _VISA_CODE.search(text) is not None
    )


def _only_after(text: str, word: str, before: str) -> bool:
    # "in any country", "for this employer": the plain words, but saying more than the US.
    words = text.split()
    return all(i > 0 and words[i - 1] == before for i, w in enumerate(words) if w == word)


def _unrestricted(option: str) -> bool:
    """'Authorized for any employer' or 'authorized and won't need sponsorship', nothing less."""
    text = norm(option)
    rest = _NO_SPONSORSHIP.sub(" ", text)
    says_free = rest != text or _has(text, ("any employer",))
    return (
        says_free
        and _has(text, _AUTHORIZED_WORDS)
        and set(rest.split()) <= _PLAIN_WORDS
        and _only_after(rest, "country", "this")
        and _only_after(rest, "employer", "any")
        and not _names_status(text)
    )


def _work_authorization(ctx: _Context, field: FormField) -> _Fact:
    if _names_other_country(field.label):
        return _Fact(None, missing=_ONLY_US_AUTH)
    auth = ctx.profile.work_authorization
    plain = {"yes", "no"} & {norm(o) for o in field.options}
    if field.is_choice and not plain:
        # Statements like AeroVironment's "for any employer" / "for my present employer only" /
        # "I require sponsorship": only the first is a profile fact, and only with no
        # sponsorship ever needed. Which of the others fits is his call, and so is the whole
        # question when any option names a status ("U.S. Citizen") he'd be expected to pick.
        statements = [o for o in field.options if _unrestricted(o)]
        free = auth.authorized_us and not (
            auth.needs_sponsorship_now or auth.needs_sponsorship_future
        )
        status = any(_names_status(o) for o in field.options)
        if free and len(statements) == 1 and not status:
            return _Fact(statements[0])
        if statements or status or any("sponsor" in norm(o) for o in field.options):
            return _Fact(None, missing="which work authorization option fits is yours to pick")
    return _Fact(auth.authorized_us)


def _yes_or_no(field: FormField) -> bool:
    options = {norm(o) for o in field.options if not is_placeholder(o)}
    return field.is_choice and options == {"yes", "no"}


# Only the direct "do you hold one now" question, with a few words for the level between.
_CLEARANCE_HELD = re.compile(
    r"^(?:do|does) you (?:currently )?(?:have|hold|possess)(?: an?| any(?: type of)?)?"
    r" (?:(?:active|current) ){0,2}(?:\S+ ){0,4}clearance$"
)
# Wordings that ask about citizenship, eligibility, the past or the job's requirement.
_CLEARANCE_OTHER = (
    "ever",
    "previously",
    "past",
    "had",
    "held",
    "inactive",
    "lapsed",
    "expired",
    "reinstated",
    "within",
    "months",
    "years",
    "citizen",
    "citizenship",
    "understand",
    "acknowledge",
    "prevent",
    "reason",
    "issue",
    "concern",
    "experience",
    "affect",
    "require",
    "required",
    "requires",
    "willing",
    "obtain",
    "eligible",
    "qualify",
)


# Asks which level or status he holds now; "highest ... held", the future, a role's need
# and willingness stay out.
_CLEARANCE_LEVEL_ASK = ("level", "status", "which", "what type", "what kind")
_CLEARANCE_LEVEL_NOW = ("hold", "have", "possess", "current", "currently", "active")
_CLEARANCE_LEVEL_BARE = re.compile(
    r"^(?:what is your )?(?:u s |us )?(?:security )?clearance (?:level|status)$"
)
_CLEARANCE_LEVEL_OTHER = (
    "held",
    "highest",
    "could",
    "would",
    "can",
    "able",
    "will",
    "attain",
    "get",
    "interested",
    "need",
    "sponsor",
    "sponsored",
    "role",
    "position",
    "did",
    "last",
)
_CLEARANCE_LEVELS = ("confidential", "secret", "top secret", "ts", "sci", "public trust")
_CLEARANCE_WILLING = ("willing", "obtain", "eligible", "able", "pursue")
# The only options that plainly say he holds none; "None, but willing to obtain" is not one.
_NO_CLEARANCE = frozenset(
    {
        "none",
        "no clearance",
        "none held",
        "n a",
        "not applicable",
        "i do not hold a clearance",
        "i do not have a clearance",
    }
)


def _clearance_held(ctx: _Context, field: FormField) -> _Fact:
    # "No" and "None" are the facts the profile gives: a held clearance's level doesn't say which
    # levels a question accepts, so those are left to the saved answers, the model or a human.
    label = norm(field.label)
    if ctx.profile.work_authorization.clearance not in ("none", "willing") or _has(
        label, _CLEARANCE_OTHER
    ):
        return _Fact(None)
    # A note after the question ("...? Note: giving false information is fraud") isn't part of it.
    question, _, rest = field.label.partition("?")
    asked = label if "?" in rest else norm(question)
    if _CLEARANCE_HELD.match(asked):
        if _yes_or_no(field):
            return _Fact(False)
        # A dropdown with unread rows is filled only if its menu turns out to be Yes and No.
        if field.kind == "combobox" and not field.options:
            return _Fact(False, lazy_yes_no=True)
    if (
        field.is_choice
        and "clearance" in label
        and _has(label, _CLEARANCE_LEVEL_ASK)
        and (_has(label, _CLEARANCE_LEVEL_NOW) or _CLEARANCE_LEVEL_BARE.match(label))
        and not _has(label, _CLEARANCE_LEVEL_OTHER)
        # Plain "None" beside "None, but willing to obtain" would say he isn't willing.
        and not any(_has(norm(o), _CLEARANCE_WILLING) for o in field.options)
    ):
        nones = [o for o in field.options if norm(o) in _NO_CLEARANCE]
        levels = [o for o in field.options if _has(norm(o), _CLEARANCE_LEVELS)]
        if len(nones) == 1 and levels:
            return _Fact(nones[0], exact=True)
    return _Fact(None)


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
            level = degree_option(field.options, value) if field.is_choice else None
            return _Fact(
                value, source, aliases=(*((level,) if level else ()), *degree_aliases(value))
            )
        # The value stays the profile's spelling; entry 1's names are tried after it.
        names = first_school_names(ctx.profile, ctx.master) if attr == "school" else None
        if names and isinstance(value, str):
            first, others = names
            aliases = tuple(n for n in (first, *others) if name_key(n) != name_key(value))
            return _Fact(value, source, aliases=aliases, exact=True)
        return _Fact(value, source)

    return resolve


def _current_job(
    attr: Literal["org", "role"], or_latest: bool = False
) -> Callable[[_Context, FormField], _Fact]:
    def resolve(ctx: _Context, _: FormField) -> _Fact:
        jobs = ctx.master.experience if ctx.master else []
        if not jobs:
            return _Fact(None, missing="the resume lists no experience")
        today = datetime.now(UTC).date()
        this_month = today.year * 12 + today.month
        held = held_jobs(jobs, today)
        if held is None:
            return _Fact(None, missing="the resume has a job date that can't be read")
        if not held:
            return _Fact(None, missing="the resume lists no job held yet")
        # The job held latest, as in describe_candidate, so an ongoing one comes first.
        ended, _start, latest = max(held, key=lambda h: (h[0], h[1]))
        if ended < this_month and not or_latest:
            # The latest job ended, so naming it as current would be false.
            return _Fact(None, missing="the resume lists no current job")
        return _Fact(getattr(latest, attr), "resume")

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


_NUMBER_WORDS = dict(
    zip(
        ("one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten"),
        range(1, 11),
        strict=True,
    ),
    eleven=11,
    twelve=12,
)
_NUM = rf"(\d+|{'|'.join(_NUMBER_WORDS)})"
_DURATION = re.compile(
    rf"(more than|over|at least|less than|under|within|up to)?\s*{_NUM}"
    rf"(?:\s*(?:-|to)\s*{_NUM})?\s*(\+|plus)?\s*(day|week|month)s?\s*(\+|plus|or more)?"
)
_UNIT_DAYS = {"day": 1, "week": 7, "month": 30}
# An offer comes later than the application and only shrinks the gap to his start date, so
# this much is taken off before judging whether an open-ended option is still true.
_OFFER_WAIT = 60


def _duration_option(option: str) -> tuple[int, bool] | None:
    """Lower bound in days and whether the option is open-ended, or None if not a duration."""
    text = option.lower().replace("\u2013", "-").strip(" .")
    if text in ("immediately", "asap", "now"):
        return 0, False
    match = _DURATION.fullmatch(text)
    if not match:
        return None
    prefix, first, _, plus, unit, tail = match.groups()
    low = int(first) if first.isdigit() else _NUMBER_WORDS[first]
    days = low * _UNIT_DAYS[unit]
    if prefix in ("more than", "over"):
        days += 1
    if prefix in ("less than", "under", "within", "up to"):
        days = 0
    return days, bool(plus or tail or prefix in ("more than", "over", "at least"))


def _start_lead(ctx: _Context, field: FormField) -> _Fact:
    start = ctx.profile.earliest_start
    if not field.is_choice or start is None:
        return _Fact(None)
    parsed = {}
    for option in field.options:
        if is_placeholder(option):
            continue
        bounds = _duration_option(option)
        if bounds is None:
            return _Fact(None)
        parsed[option] = bounds
    open_ended = [(o, days) for o, (days, is_open) in parsed.items() if is_open]
    if len(open_ended) != 1:
        return _Fact(None)
    option, days = open_ended[0]
    lead = (start - datetime.now(UTC).date()).days
    if lead - _OFFER_WAIT < days:
        return _Fact(None)
    return _Fact(option, exact=True)


def _profile(
    get: Callable[[Profile], str | bool | date | None], what: str
) -> Callable[[_Context, FormField], _Fact]:
    def resolve(ctx: _Context, _: FormField) -> _Fact:
        return _Fact(get(ctx.profile), missing=f"the profile has no {what}")

    return resolve
