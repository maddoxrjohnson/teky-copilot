"""The repeated entries a form asks for one at a time, Workday's way: a Work Experience, an
Education and a Language for each one there is, and a box to add skills to. Each is answered
from the master resume and the profile, by its number: Work Experience 2 is the second job.
"""

import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from typing import Literal

from teky.apply.form import FormField
from teky.apply.profile import Language, Profile, ProfileEducation, major_of, resolve_education
from teky.apply.sheet import (
    DETERMINISTIC_CONFIDENCE,
    SHORT_LABEL_WORDS,
    Answer,
    Source,
    Unanswered,
    equal_option,
    has,
    name_key,
    names_a_school,
    norm,
    pick_option,
)
from teky.resume.models import Experience, MasterResume

Kind = Literal["work", "education", "language"]

# What a section is called on the page, for its entries' headings and its Add button.
SECTIONS: dict[Kind, str] = {
    "work": "Work Experience",
    "education": "Education",
    "language": "Languages",
}
_HEADING = re.compile(r"^(work experience|education|languages?)\s+(\d+)$", re.IGNORECASE)
_KEY = re.compile(r"\b(workExperience|education|language)-(\d+)-", re.IGNORECASE)
# Greenhouse's education block, counted from 0: "#school--0", "#start-year--1".
_GREENHOUSE_EDU = re.compile(
    r"#(?:school|degree|discipline|start-month|start-year|end-month|end-year)--(\d+)$"
)
# Its employment block uses one dash: "#company-name-0", "#start-date-year-0", "#current-role-0_1".
_GREENHOUSE_WORK = re.compile(
    r"#(?:company-name|title|start-date-month|start-date-year|end-date-month|end-date-year"
    r"|current-role)-(\d+)(?:_\d+)?$"
)
_KINDS: dict[str, Kind] = {
    "work experience": "work",
    "workexperience": "work",
    "education": "education",
    "language": "language",
    "languages": "language",
}
_MONTH = re.compile(
    r"\b(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+(\d{4})\b", re.IGNORECASE
)
_MONTHS = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"]


@dataclass(frozen=True, slots=True)
class Job:
    org: str
    role: str
    location: str | None
    start: date | None
    end: date | None
    current: bool
    description: str


@dataclass(frozen=True, slots=True)
class School:
    name: str
    other_names: tuple[str, ...]
    degree: str
    major: str | None
    gpa: str | None
    gpa_only_when_required: bool
    start: date | None
    end: date | None


def month_of(text: str | None, *, last: bool = False) -> date | None:
    found = _MONTH.findall(text or "")
    if not found:
        return None
    name, year = found[-1] if last else found[0]
    return date(int(year), _MONTHS.index(name.lower()[:3]) + 1, 1)


def month_index(d: date) -> int:
    return d.year * 12 + d.month


_MONTH_NAMES = (
    "january", "february", "march", "april", "may", "june", "july", "august", "september",
    "october", "november", "december",
)  # fmt: skip
_NAMED_MONTH = re.compile(r"([a-z]{3,9})\.?\s+(\d{4})")
_NUMBERED_MONTH = re.compile(r"(?P<year>\d{4})-(?P<month>\d{2})(?:-\d{2})?|(\d{1,2})/(\d{4})")
ONGOING = frozenset({"", "present", "current", "now"})


def _month_number(year: int | str, month: int) -> int | None:
    return int(year) * 12 + month if 1 <= month <= 12 else None


def read_month(value: str | date | None, today: date, *, end: bool = False) -> int | None:
    # A count of months, so two dates can be compared and the months between them listed. None
    # is a date that can't be read, which is not the same as an end left open.
    if isinstance(value, date):
        return _month_number(value.year, value.month)
    text = (value or "").strip().lower()
    if end and text in ONGOING:
        return _month_number(today.year, today.month)
    if re.fullmatch(r"\d{4}", text):
        return _month_number(text, 12 if end else 1)
    if named := _NAMED_MONTH.fullmatch(text):
        # Three letters are enough to tell the months apart, so "Sept" and "Sep." both read.
        months = [n for n, name in enumerate(_MONTH_NAMES, 1) if name.startswith(named[1])]
        return _month_number(named[2], months[0]) if months else None
    if numbered := _NUMBERED_MONTH.fullmatch(text):
        year, month = numbered["year"] or numbered[4], numbered["month"] or numbered[3]
        return _month_number(year, int(month))
    return None


def earliest_month(value: str | date | None, today: date) -> int | None:
    # A start written as several terms ("Jun-Aug 2024, Jun") has no single date; this is its
    # earliest month that carries its own year (a bare "Jun" is skipped). None when it has none.
    if (whole := read_month(value, today)) is not None or not isinstance(value, str):
        return whole
    text = value.strip().lower()
    found = (
        read_month(m[0], today)
        for pattern in (_NAMED_MONTH, _NUMBERED_MONTH)
        for m in pattern.finditer(text)
    )
    return min((n for n in found if n is not None), default=None)


def months_held(start: int, end: int, until: int) -> range:
    """The months from start to end, both counted, stopping at until."""
    return range(start, min(end, until) + 1)


def held_jobs(
    experience: Sequence[Experience], today: date
) -> list[tuple[int, int, Experience]] | None:
    """Each job started by today, as (last month held, capped at this one; first month; job).
    None when a job's dates can't be read."""
    this_month = today.year * 12 + today.month
    held = []
    for job in experience:
        # A resume can put two terms under one heading, so the start may be a span.
        start, end = earliest_month(job.start, today), read_month(job.end, today, end=True)
        if start is None or end is None:
            return None
        # Read as one span, a start listing terms would claim the gaps between them as
        # held, so it is only trusted once the job has ended.
        if read_month(job.start, today) is None and end >= this_month:
            return None
        # An internship that hasn't started is not a job he has held.
        if start <= this_month:
            held.append((min(end, this_month), start, job))
    return held


_LEGAL_SUFFIXES = ("inc", "llc", "ltd", "corp", "corporation", "co", "company", "plc", "l p")


def employer_key(name: str) -> str:
    key = name_key(name)
    while stripped := next(
        (key[: -len(s) - 1] for s in _LEGAL_SUFFIXES if key.endswith(f" {s}")), None
    ):
        key = stripped
    return key


def is_current_employer(company: str, master: MasterResume | None, today: date) -> bool:
    # Strict on purpose: a near name ("Riverbend" for "Riverbend Health") is another employer.
    if not (wanted := employer_key(company)) or master is None:
        return False
    this_month = today.year * 12 + today.month
    # Each of its jobs alone, so a date that can't be read elsewhere on the resume doesn't hide it.
    return any(
        (held := held_jobs([job], today)) and held[0][0] == this_month
        for job in master.experience
        if employer_key(job.org) == wanted
    )


def jobs(profile: Profile, master: MasterResume | None) -> list[Job]:
    """One per stretch of work: the profile's work history where it splits a job, else each job
    on the resume with the dates it shows."""
    entries = {e.id: e for e in (master.experience if master else [])}

    def described(entry_id: str) -> str:
        return "\n".join(f"• {b.text}" for b in entries[entry_id].bullets)

    if profile.work_history:
        return [
            Job(
                org=entries[p.entry].org,
                role=entries[p.entry].role,
                location=entries[p.entry].location,
                start=p.start,
                end=p.end,
                current=p.end is None,
                description=described(p.entry),
            )
            for p in profile.work_history
            if p.entry in entries
        ]
    return [
        Job(
            org=e.org,
            role=e.role,
            location=e.location,
            start=month_of(e.start),
            end=month_of(e.end, last=True),
            current=e.end.strip().lower() == "present",
            description=described(e.id),
        )
        for e in entries.values()
    ]


def keyed_other_names(profile: Profile, school: str) -> list[str]:
    """The names saved for this school, whichever way its key is spelled."""
    found = name_key(school)
    return [
        n
        for key, names in profile.school_other_names.items()
        if name_key(key) == found
        for n in names
    ]


def _other_names(
    resume_school: str, mine: ProfileEducation | None, keyed: Sequence[str]
) -> tuple[str, ...]:
    candidates = [*([mine.school, *mine.other_names] if mine else []), *keyed]
    candidates += [w for n in (resume_school, *candidates) if (w := _whole_school(n))]
    # Keyed by spelling, so "NSU" and "nsu" are searched for once.
    names = {name_key(resume_school): resume_school}
    for n in candidates:
        names.setdefault(name_key(n), n)
    return tuple(names.values())[1:]


# "Lakemont University, School of Business": only a last part that is a "School of" or the
# like, so a campus before it stays. A named one ("Westbrook Pike School") could be a campus.
_UNIT_OF = re.compile(
    r"^(?P<whole>.+)(?:\s*,\s*|\s+[-\u2013\u2014]\s+)(?:the\s+)?(?:graduate\s+)?"
    r"(?:school|college|faculty|department|division)\s+of\s[^,\u2013\u2014]+$",
    re.IGNORECASE,
)


# A system's colleges are schools of their own: "City University of New York, College of X" is X.
_SYSTEMS = frozenset(
    {
        "city university of new york",
        "state university of new york",
        "university of california",
        "california state university",
    }
)


def _whole_school(name: str) -> str | None:
    """The university a school or college within it is part of, as a list may name only that."""
    found = _UNIT_OF.match(name.strip())
    if not found or not names_a_school(found["whole"]):
        return None
    whole = name_key(found["whole"])
    if whole in _SYSTEMS or whole.endswith(" system"):
        return None
    return found["whole"]


def first_school_names(
    profile: Profile, master: MasterResume | None
) -> tuple[str, tuple[str, ...]] | None:
    """The first school's own name and its other names: what a standalone School question
    is answered from, the same as entry 1's."""
    if master and master.education:
        first = schools(profile, master)[0]
        return first.name, first.other_names
    own = resolve_education(profile, master)
    if own is None:
        return None
    keyed = keyed_other_names(profile, own.school)
    return own.school, _other_names(own.school, own, keyed)


def schools(profile: Profile, master: MasterResume | None) -> list[School]:
    resumed = master.education if master else []
    own = resolve_education(profile, master)
    found: list[School] = []
    for i, e in enumerate(resumed):
        # The profile speaks for the first school, the one being attended or last finished.
        mine = own if i == 0 else None
        major = (mine.major if mine else None) or major_of(e.degree)
        found.append(
            School(
                name=e.school,
                other_names=_other_names(
                    e.school, mine, keyed_other_names(profile, e.school) if i == 0 else ()
                ),
                degree=e.degree,
                major=major,
                gpa=(mine.gpa if mine else None) or e.gpa,
                gpa_only_when_required=bool(mine and mine.gpa_only_when_required),
                start=(mine.start if mine else None) or month_of(e.start) or month_of(e.form_start),
                end=(mine.graduation if mine else None) or month_of(e.end, last=True),
            )
        )
    return found


# Enough to show the range without padding the application; the resume lists its strongest first.
MAX_SKILLS = 20


def skills(master: MasterResume | None) -> list[str]:
    groups = master.skills.values() if master else []
    return list(dict.fromkeys(s for group in groups for s in group))[:MAX_SKILLS]


def wanted(profile: Profile, master: MasterResume | None) -> dict[str, int]:
    """How many entries of each section the resume and profile fill."""
    return {
        SECTIONS["work"]: len(jobs(profile, master)),
        SECTIONS["education"]: len(schools(profile, master)),
        SECTIONS["language"]: len(profile.languages),
    }


def entry_of(field: FormField) -> tuple[Kind, int] | None:
    """Which entry a field belongs to, by its heading ("Work Experience 2") or its key."""
    # CVS labels an entry's "I currently work here" box with the entry's own heading.
    for text in (field.section, field.label):
        if text and (found := _HEADING.match(text.strip())):
            return _KINDS[found.group(1).lower()], int(found.group(2))
    if found := _KEY.search(field.key):
        return _KINDS[found.group(1).lower()], int(found.group(2))
    if found := _GREENHOUSE_EDU.match(field.key):
        return "education", int(found.group(1)) + 1
    if found := _GREENHOUSE_WORK.match(field.key):
        return "work", int(found.group(1)) + 1
    return None


StartPart = Literal["month", "year", "date"]


def school_start_part(field: FormField) -> tuple[int, StartPart] | None:
    """Which school's start date a field asks for, and whether its month, its year or both."""
    where = entry_of(field)
    if where is None or where[0] != "education":
        return None
    label = norm(field.label)
    # The parts a school's answer is matched by before its start, so those win here too.
    if _is(label, *_SCHOOL_PHRASES, "degree", *_MAJOR_PHRASES, *_GPA_PHRASES):
        return None
    if not _is(label, *_START_PHRASES):
        return None
    last = label.split()[-1:]
    if last == ["year"] or _is(label, "first year attended"):
        return where[1], "year"
    return where[1], "month" if last == ["month"] else "date"


def school_name_entry(field: FormField) -> int | None:
    """Which school's name a field asks for, by the same words its answer is matched by."""
    where = entry_of(field)
    if where is None or where[0] != "education" or field.kind == "checkbox":
        return None
    return where[1] if _is(norm(field.label), *_SCHOOL_PHRASES) else None


def start_on_record(parts: dict[StartPart, str]) -> str | None:
    """A school's start as the forms-only start takes it ("Aug 2023"), from a full date or from
    a month and a year; None until both are known."""
    when = parts.get("date", "").strip().lower()
    if named := _NAMED_MONTH.fullmatch(when):
        month, year = _month_named(named[1]), named[2]
    elif numbered := _NUMBERED_MONTH.fullmatch(when):
        month = int(numbered["month"] or numbered[3])
        year = numbered["year"] or numbered[4]
    else:
        said = parts.get("month", "").strip().lower()
        month = int(said) if said.isdigit() else _month_named(said)
        year = parts.get("year", "").strip()
    if month is None or not 1 <= month <= 12 or not re.fullmatch(r"\d{4}", year):
        return None
    return f"{_MONTHS[month - 1].title()} {year}"


def _month_named(name: str) -> int | None:
    return next(
        (n for n, m in enumerate(_MONTH_NAMES, 1) if len(name) >= 3 and m.startswith(name)), None
    )


def _ym(when: date | None, label: str = "") -> str | None:
    """YYYY-MM, or just the year or month where the box asks for only that."""
    if when is None:
        return None
    last = label.split()[-1:]
    if last == ["year"]:
        return f"{when:%Y}"
    if last == ["month"]:
        return f"{when:%B}"
    return f"{when:%Y-%m}"


def _month_aliases(when: date | None, label: str) -> tuple[str, ...]:
    if when is None or label.split()[-1:] != ["month"]:
        return ()
    return (f"{when:%b}", f"{when:%m}", str(when.month))


def _answer(
    field: FormField,
    value: str | list[str] | None,
    *,
    source: Source,
    why: str,
    aliases: Sequence[str] = (),
    missing: str = "",
    exact: bool = False,
    near: Sequence[str] | None = None,
) -> Answer | Unanswered:
    if value is None or value == "":
        return Unanswered(field_key=field.key, reason=missing or f"nothing on record for {why}")
    # A search box has no list to look them up in, so they're typed there too.
    searched = field.kind == "combobox" and not field.options
    other_names = [a for a in aliases if a != value] if exact or searched else []
    if isinstance(value, str) and field.is_choice:
        # A name must be the list's word for word: a near one is another school.
        if exact:
            option = equal_option(field.options, [value, *aliases])
        elif near is not None:
            # Only these may start a row or be near one; the rest must be its whole name.
            option = equal_option(field.options, [value, *aliases]) or pick_option(
                field.options, [value, *near]
            )
        else:
            option = pick_option(field.options, [value, *aliases])
        if option is None and field.kind != "combobox":
            return Unanswered(field_key=field.key, reason=f"{value!r} isn't one of {field.options}")
        # A long dropdown's rows past those read are looked for when it's filled, by every name.
        if option is None:
            other_names = [a for a in aliases if a != value]
        option = option or value
        value = [option] if field.kind == "checkbox" else option
    return Answer(
        field_key=field.key,
        value=value,
        source=source,
        confidence=DETERMINISTIC_CONFIDENCE,
        rationale=why,
        aliases=other_names,
        exact_name=exact,
    )


def _ticked(field: FormField, on: bool, why: str) -> Answer:
    return Answer(
        field_key=field.key,
        value=field.options[:1] if on else [],
        source="profile",
        confidence=DETERMINISTIC_CONFIDENCE,
        rationale=why,
    )


def _is(label: str, *phrases: str) -> bool:
    return has(label, phrases)


def _is_skills_box(field: FormField, label: str, master: MasterResume | None) -> bool:
    if not _is(label, "skills", "skill") or entry_of(field) or field.kind == "checkbox":
        return False
    # An attestation or a long question that says "skills" in passing is not a skills box.
    if len(label.split()) > SHORT_LABEL_WORDS:
        return False
    if field.is_choice and field.options:
        return any(pick_option(field.options, [s], close=False) for s in skills(master))
    return True


def entry_answer(
    field: FormField, profile: Profile, master: MasterResume | None
) -> Answer | Unanswered | None:
    """None when the field isn't part of an entry, or a skills box."""
    label = norm(field.label)
    if _is_skills_box(field, label, master):
        found = skills(master)
        return _answer(field, found or None, source="resume", why="the resume's skills")
    where = entry_of(field)
    if where is None:
        return None
    kind, number = where
    # Past what the resume has, as an entry the site added itself: nobody's guess, a person's.
    have = {"work": len(jobs(profile, master)), "education": len(schools(profile, master))}
    if number > have.get(kind, len(profile.languages)):
        reason = f"{SECTIONS[kind]} {number} is more than the resume and profile have"
        return Unanswered(field_key=field.key, reason=reason)
    if kind == "work":
        return _job_answer(field, label, number, jobs(profile, master))
    if kind == "education":
        return _school_answer(field, label, number, schools(profile, master))
    return _language_answer(field, label, number, profile.languages)


def _job_answer(field: FormField, label: str, number: int, held: list[Job]) -> Answer | Unanswered:
    job = held[number - 1]
    why = f"job {number} on the resume, at {job.org}"
    said = " ".join([label, *map(norm, field.options)])
    if field.kind == "checkbox" and _is(said, "currently work here", "current", "currently"):
        return _ticked(field, job.current, why)
    # IBM asks "Is current position?" with a Yes/No dropdown.
    if field.is_choice and _is(norm(field.label), "current position", "currently work here"):
        return _answer(field, "Yes" if job.current else "No", source="resume", why=why)
    if job.current and _is(label, "to", "end date", "end"):
        return Unanswered(field_key=field.key, reason="it's the current job")
    parts: list[tuple[tuple[str, ...], str | None, tuple[str, ...]]] = [
        (("job title", "title", "position"), job.role, ()),
        (("company", "employer", "organization"), job.org, ()),
        (("location",), job.location, ()),
        (("from", "start date", "start"), _ym(job.start, label), _month_aliases(job.start, label)),
        (("to", "end date", "end"), _ym(job.end, label), _month_aliases(job.end, label)),
        (("role description", "description", "responsibilities"), job.description, ()),
    ]
    for phrases, value, aliases in parts:
        if _is(label, *phrases):
            return _answer(field, value, source="resume", why=why, aliases=aliases)
    return Unanswered(field_key=field.key, reason=f"no part of a job answers {field.label!r}")


_BACHELOR = ("Bachelor's Degree", "Bachelor's", "Bachelors")
_BS = ("Bachelor of Science", "BS", "B.S.")
_BA = ("Bachelor of Arts", "BA", "B.A.")
_MASTER = ("Master's Degree", "Master's", "Masters")
_MS = ("Master of Science", "MS", "M.S.")
_MA = ("Master of Arts", "MA", "M.A.")


# Most specific first: "bachelor of arts" must be tried before the bare level, and a B.A.Sc. or
# a B.S.W. before the B.A. and B.S. its letters start with: those get the level alone.
_DEGREE_SPELLINGS = (
    (r"b (a sc?|s w)\b", _BACHELOR),
    (r"m (a sc?|s w)\b", _MASTER),
    (r"(b s|bs|bachelor of science)\b", _BACHELOR + _BS),
    (r"(b a|ba|bachelor of arts)\b", _BACHELOR + _BA),
    (r"bachelor\b", _BACHELOR),
    (r"(m s|ms|master of science)\b", _MASTER + _MS),
    (r"(m a|ma|master of arts)\b", _MASTER + _MA),
    (r"master\b", _MASTER),
)


def degree_aliases(degree: str) -> tuple[str, ...]:
    """Spellings of the degree's level, then of the degree itself, in the order to try them: a
    B.A. is never given the science spellings."""
    text = norm(degree)
    return next((names for pattern, names in _DEGREE_SPELLINGS if re.match(pattern, text)), ())


def _level_key(text: str) -> str:
    key = norm(text)
    for singular in ("bachelor", "master"):
        key = key.replace(f"{singular} s", f"{singular}s")
    return key.removesuffix(" or equivalent")


def degree_option(options: Sequence[str], degree: str) -> str | None:
    """The option naming just this level, for lists that write "Bachelors Degree or Equivalent":
    never "... with Honours" or "Masters of Business Administration", which a prefix would take."""
    keyed = [(o, _level_key(o)) for o in options]
    for key in map(_level_key, degree_aliases(degree)):
        if hit := next((o for o, k in keyed if k == key), None):
            return hit
    return None


# Lists that spell a major as the federal CIP family name; nothing broader is guessed.
_MAJOR_ALIASES = {
    "computer science": ("Computer and Information Science", "Computer and Information Sciences"),
}


# "International Relations — Governance": the field, then its concentration.
_CONCENTRATION = re.compile(r"\s*[\u2013\u2014:]\s*|\s+-\s+")


def major_aliases(major: str) -> tuple[str, ...]:
    return _MAJOR_ALIASES.get(norm(major), ())


def major_names(major: str) -> tuple[str, ...]:
    """Names a list may give the major by: for one written with its concentration, its field
    (never the concentration alone), then the CIP family of either."""
    field = _CONCENTRATION.split(major.strip(), maxsplit=1)[0].strip()
    if not field or norm(field) == norm(major):
        return major_aliases(major)
    return (field, *major_aliases(major), *major_aliases(field))


_SCHOOL_PHRASES = ("school or university", "school", "university", "institution", "college")
_MAJOR_PHRASES = ("field of study", "major", "discipline")
_GPA_PHRASES = ("gpa", "overall result", "grade average", "grade point average")
_START_PHRASES = ("from", "first year attended", "start")


def _school_answer(
    field: FormField, label: str, number: int, attended: list[School]
) -> Answer | Unanswered:
    school = attended[number - 1]
    why = f"school {number} on the resume, {school.name}"
    gpa = _is(label, *_GPA_PHRASES)
    if gpa and school.gpa_only_when_required and not field.required:
        return Unanswered(field_key=field.key, reason="the GPA is given only where it's required")
    degree = degree_aliases(school.degree)
    if field.is_choice and (level := degree_option(field.options, school.degree)):
        degree = (level, *degree)
    # Each part: the words that ask for it, its value, and other ways an option may spell it.
    parts: list[tuple[tuple[str, ...], str | None, tuple[str, ...]]] = [
        (
            _SCHOOL_PHRASES,
            school.name,
            school.other_names,
        ),
        (
            ("degree",),
            degree[0] if degree and field.is_choice else school.degree,
            (school.degree, *degree),
        ),
        (
            _MAJOR_PHRASES,
            school.major,
            major_names(school.major) if school.major else (),
        ),
        (_GPA_PHRASES, school.gpa, ()),
        (
            _START_PHRASES,
            _ym(school.start, label),
            _month_aliases(school.start, label),
        ),
        (
            ("to", "last year attended", "actual or expected", "end", "graduation"),
            _ym(school.end, label),
            _month_aliases(school.end, label),
        ),
    ]
    for phrases, value, aliases in parts:
        if _is(label, *phrases):
            return _answer(
                field,
                value,
                source="profile",
                why=why,
                aliases=aliases,
                exact=phrases is _SCHOOL_PHRASES,
                # "International Relations" for "... — Governance" starts "... - Marketing" too.
                near=major_aliases(school.major)
                if phrases is _MAJOR_PHRASES and school.major
                else None,
            )
    return Unanswered(field_key=field.key, reason=f"no part of a school answers {field.label!r}")


# Best first, for a language spoken natively or fluently.
_FLUENT_LEVELS = ("native", "bilingual", "fluent", "expert", "advanced", "proficient", "5", "4")


def _language_answer(
    field: FormField, label: str, number: int, spoken: list[Language]
) -> Answer | Unanswered:
    language = spoken[number - 1]
    why = f"language {number} in the profile, {language.name}"
    if field.kind == "checkbox" and _is(label, "fluent", "native"):
        return _ticked(field, language.fluent or language.native, why)
    if _is(label, "language"):
        return _answer(field, language.name, source="profile", why=why)
    if field.is_choice and (language.fluent or language.native):
        # Reading, Speaking, Writing and the like: the highest level the list offers.
        levels = _FLUENT_LEVELS if language.native else _FLUENT_LEVELS[2:]
        for level in levels:
            if hit := next((o for o in field.options if _is(norm(o), level)), None):
                return _answer(field, hit, source="profile", why=why)
    return Unanswered(field_key=field.key, reason=f"the profile doesn't say {field.label!r}")
