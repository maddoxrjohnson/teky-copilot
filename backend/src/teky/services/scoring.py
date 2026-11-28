import re
from datetime import UTC, date, datetime

from pydantic import BaseModel, Field

from teky.apply.entries import months_held
from teky.apply.profile import Profile
from teky.ats.resolver import countries, location_agreement
from teky.db.models import Job
from teky.domain.enums import Workplace
from teky.llm.base import LLM
from teky.llm.untrusted import UNTRUSTED_NOTE, untrusted
from teky.preferences import Preferences
from teky.resume.models import MasterResume

MAX_DESCRIPTION_CHARS = 8_000
# location_agreement gives 0.7 when one side is unknown or too coarse to compare. Those pass,
# so the scorer can weigh them; a definite clash (another city or state) doesn't.
LOCATION_PASS = 0.7
# A job the posting rules out (part-time hours, a date or a requirement they can't meet) is
# scored at min_fit over this, which is under the middle band's lower edge of min_fit / 2.
RULED_OUT_DIVISOR = 4

SYSTEM = """\
You judge how well a job posting fits one candidate's job search.

Score from 0 to 1:
- 0.8 and up: the role is one of their target titles or closely adjacent work, at their level, \
and asks for skills they have.
- 0.5 to 0.8: a plausible fit with gaps a recruiter might overlook.
- below 0.5: clearly different work (a title that differs from the target titles is not a \
different field by itself), a level well above theirs, or requirements they clearly miss.

reasons: the few facts that decided the score. red_flags: anything that would make applying a \
waste of time, such as required years of experience, an unpaid role or a location they can't \
work from. Judge only from what the posting says; leave red_flags empty if none.

part_time: true only if the posting says the role is part-time. date_clash: true only when the \
posting rules out the candidate's graduation date: a graduation window or class year it misses, or \
a term or start date outside summer that falls before they finish school, or a regular job (not an \
internship or co-op) that must start before they finish school, even in summer, or a requirement \
to be currently enrolled (or to return to school after the term) once they have finished every \
school. date_clash_note: when date_clash is true, say which in a few words (for example \
"graduating December 2027 to June 2028" for someone who graduates earlier). Work dates that start \
after they graduate are never a clash by themselves: an internship or co-op held after graduation \
is fine unless the posting's graduation window or class year misses theirs. A requirement to be \
enrolled in school, or to return to school after the term, is not a clash by itself either, while \
they are still in school (a school in CANDIDATE that they finish this month or later). Once they \
have finished every school, a posting that requires current enrollment, or a return to school \
after the term, rules them out: that is a clash (date_clash_note e.g. "requires current \
enrollment; graduated June 2021"). If CANDIDATE lists no school and gives no years of \
experience, a requirement to be enrolled, or to return to school after the term, is never a \
clash; if it lists no school but gives years of experience, they have finished school. \
Otherwise set date_clash false and leave date_clash_note empty. Judge both only from the \
posting. The date in brackets after each school in CANDIDATE is when they finish (or \
finished) it. Today is {today}.

hard_blocker: true only when the posting REQUIRES something the candidate clearly can't meet: \
(a) a minimum of years of experience that is at least 3 years and at least double theirs (for a \
range like 3-5 years the minimum is its lower end; count their years from the dated jobs in \
CANDIDATE when it gives no years line); (b) a clearance the \
role needs them to hold already, which CANDIDATE says they don't hold ("able to obtain" or \
"eligible for" never counts); (c) a work location the role requires that is outside the \
locations PREFERENCES accepts (outside the US when it lists none). Never a blocker: years marked \
preferred or nice to have, years with "or equivalent experience" they have, years within reach \
(for example 2+ years, or a range starting under 3 like 0-3 years), or remote work they can do \
from an accepted place. hard_blocker_note: \
when hard_blocker is true, say which in a few words (for example "requires 10+ years; they have \
about 1"). Otherwise set hard_blocker false and leave hard_blocker_note empty.

How to read the candidate:
- Their field is their target titles plus closely adjacent roles: the same kind of work using \
skills they have (for "Business Analyst", a "Systems Analyst" or "Operations Analyst" too). Judge \
the work the posting describes, not the title alone.
- A skill they list is one they know well. One they used in a job counts for more, but never treat \
a listed skill as missing.
- A clearance requirement is only a problem if they can't meet it: a US citizen willing to get \
one meets "able to obtain a clearance"; a clearance the role needs them to hold already, which \
they don't, is a gap.
- Locations are in order of preference. The first is where they most want to be; the others \
are acceptable and cost a little, never a red flag.
- On-site or hybrid work in a place they accept is never a red flag and costs nothing; neither \
does a posting that asks them to work from or move to such a place. Only a place outside their \
locations (outside the US when they list none) or remote work when remote is not wanted is a \
location problem.

PREFERENCES
{preferences}

CANDIDATE
{candidate}

{untrusted_note}
"""


# Words that only say a role is an internship.
INTERN_WORDS = re.compile(r"\b(?:intern(?:ship)?s?|co-?ops?)\b", re.IGNORECASE)
# Teky's own words, kept outside the posting's untrusted block.
INTERNSHIP_NOTE = (
    "Teky's note, not part of the posting: this role comes from a list of internships the "
    "candidate chose to follow, so they want internships like it. Judge it as an internship: "
    "being one, and the level that comes with it, count neither for nor against it."
)


class FitScore(BaseModel):
    score: float = Field(ge=0.0, le=1.0)
    reasons: list[str] = []
    red_flags: list[str] = []
    part_time: bool = False
    date_clash: bool = False
    date_clash_note: str = ""
    hard_blocker: bool = False
    hard_blocker_note: str = ""
    # The model's own score when a rule above capped it.
    uncapped: float | None = None


def _mentions(text: str, keyword: str) -> bool:
    pattern = rf"(?<!\w){re.escape(keyword.casefold())}(?!\w)"
    return re.search(pattern, text.casefold()) is not None


def internship(job: Job) -> bool:
    """Whether the job came from a list of internships. Needs `sources` loaded."""
    return any(source.raw.get("internship") is True for source in job.sources)


def prefilter(prefs: Preferences, job: Job, *, internship: bool = False) -> str | None:
    """Return why the job is rejected without asking the LLM, or None if it should be scored."""
    if rejection := excluded_title(prefs, job.title, internship=internship):
        return rejection
    text = f"{job.title}\n{job.description or ''}"
    for keyword in _applying(prefs.excluded_keywords.anywhere, internship=internship):
        if _mentions(text, keyword):
            return f"posting mentions {keyword!r}"
    return _location_rejection(prefs, job)


def excluded_title(prefs: Preferences, title: str, *, internship: bool = False) -> str | None:
    for keyword in _applying(prefs.excluded_keywords.title, internship=internship):
        if _mentions(title, keyword):
            return f"title mentions {keyword!r}"
    return None


def _applying(keywords: list[str], *, internship: bool) -> list[str]:
    # Turning on a list of internships says the user wants them, whatever their rules say.
    if not internship:
        return keywords
    return [keyword for keyword in keywords if not INTERN_WORDS.fullmatch(keyword.strip())]


def _location_rejection(prefs: Preferences, job: Job) -> str | None:
    remote, _ = location_agreement("Remote", Workplace.REMOTE, job.location, job.workplace)
    named = countries(job.location, job.workplace)
    wanted = {"us"} | {c for place in prefs.locations for c in countries(place, Workplace.UNKNOWN)}
    if remote == 1.0:
        if not prefs.remote_ok:
            return "remote, and remote work is off"
        # Remote work usually has to be done from the country the role is in.
        if None in named or "us" in named or named & wanted:
            return None
        return f"remote, but based in {sorted(c for c in named if c)[0]}"
    # Only when every place it names is abroad; a list with the US or a country-less place stays.
    if named and None not in named and not named & wanted:
        return f"{job.location} is outside the US"
    if not prefs.locations:
        return None
    best = max(
        location_agreement(place, Workplace.UNKNOWN, job.location, job.workplace)[0]
        for place in prefs.locations
    )
    return None if best >= LOCATION_PASS else f"{job.location} is not in the preferred locations"


def rejection_kind(reason: str) -> str:
    """The rule behind a prefilter reason, for counting rejections without the place or word."""
    if reason.endswith(" is outside the US"):
        return "outside the US"
    if reason.endswith(" is not in the preferred locations"):
        return "not in the preferred locations"
    if reason.startswith("remote, but based in "):
        return "remote, but based abroad"
    if reason.startswith("remote, and remote work is off"):
        return "remote work is off"
    for kind in ("title mentions", "posting mentions"):
        if reason.startswith(kind):
            return kind
    return reason


def describe_preferences(prefs: Preferences) -> str:
    if prefs.locations:
        where = f"Locations, most wanted first: {', '.join(prefs.locations)}; remote " + (
            "also fine" if prefs.remote_ok else "not wanted"
        )
    elif prefs.remote_ok:
        where = "Locations: any US location, on-site, hybrid or remote"
    else:
        where = "Locations: any US location, on-site or hybrid; remote not wanted"
    hours = "full-time or part-time" if prefs.part_time_ok else "full-time only"
    lines = [f"Target titles: {', '.join(prefs.titles)}", where, f"Hours: {hours}"]
    if prefs.travel_ok is not None:
        lines.append("Travel: " + ("fine" if prefs.travel_ok else "not wanted"))
    if prefs.keywords:
        lines.append(f"Interested in: {', '.join(prefs.keywords)}")
    avoid = [*prefs.excluded_keywords.title, *prefs.excluded_keywords.anywhere]
    if avoid:
        lines.append(f"Avoids: {', '.join(avoid)}")
    return "\n".join(lines)


_CLEARANCE = {
    "none": "no security clearance, and not seeking one",
    "willing": "no security clearance yet; willing to get one",
    "secret": "holds an active Secret clearance",
    "top_secret": "holds an active Top Secret clearance",
}


# With this much work since their last degree, a candidate is described by it before the degree.
EXPERIENCED_MONTHS = 24
_MONTH_NAMES = (
    "january", "february", "march", "april", "may", "june", "july", "august", "september",
    "october", "november", "december",
)  # fmt: skip
_NAMED_MONTH = re.compile(r"([a-z]{3,9})\.?\s+(\d{4})")
_NUMBERED_MONTH = re.compile(r"(?P<year>\d{4})-(?P<month>\d{2})(?:-\d{2})?|(\d{1,2})/(\d{4})")
_ONGOING = frozenset({"", "present", "current", "now"})


def _month_number(year: int | str, month: int) -> int | None:
    return int(year) * 12 + month if 1 <= month <= 12 else None


def _read_month(value: str | date | None, today: date, *, end: bool = False) -> int | None:
    # A count of months, so two dates can be compared and the months between them listed. None
    # is a date that can't be read, which is not the same as an end left open.
    if isinstance(value, date):
        return _month_number(value.year, value.month)
    text = (value or "").strip().lower()
    if end and text in _ONGOING:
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


def _schools(
    master: MasterResume, profile: Profile | None, today: date
) -> list[tuple[int, int]] | None:
    dated: list[tuple[str | date | None, str | date | None]]
    if master.education:
        dated = [(school.start, school.end) for school in master.education]
    elif profile is not None and profile.education is not None:
        dated = [(profile.education.start, profile.education.graduation)]
    else:
        dated = []
    schools: list[tuple[int, int]] = []
    for began, ended in dated:
        finished = _read_month(ended, today, end=True)
        if finished is None:
            return None
        entered = _read_month(began, today)
        if began and entered is None:
            return None
        # A school that doesn't say when it began covers only the month it ended.
        schools.append((entered or finished, finished))
    return schools


def _experience(master: MasterResume, profile: Profile | None, today: date) -> str | None:
    this_month = today.year * 12 + today.month
    # The resume's jobs only, never the profile's work history: they are the ones listed further
    # down, so the years and the lines agree. One date that can't be read, or that runs
    # backwards, and no number is given.
    jobs = []
    for job in master.experience:
        start, end = _read_month(job.start, today), _read_month(job.end, today, end=True)
        if start is None or end is None:
            return None
        if start > this_month:
            continue
        if end < start:
            return None
        jobs.append((start, end, job))

    schools = _schools(master, profile, today)
    if schools is None:
        return None

    # Someone still studying has an end of today or later, so nothing counts as after it.
    graduated = max((finished for _, finished in schools), default=0)
    since: set[int] = set()
    counted: set[int] = set()
    for start, end, _ in jobs:
        held = months_held(start, end, this_month)
        last = min(end, this_month)
        since.update(month for month in held if month > graduated)
        # A job held wholly while at a school is part of studying there.
        if not any(began <= start and last <= finished for began, finished in schools):
            counted.update(held)
    if len(since) < EXPERIENCED_MONTHS:
        return None
    # The job held latest, so a current job comes before a short one that started after it.
    _, _, latest = max(jobs, key=lambda held: (min(held[1], this_month), held[0]))
    return f"{len(counted) // 12} years of experience, most recently {latest.role} at {latest.org}"


def describe_candidate(
    master: MasterResume, profile: Profile | None = None, *, today: date | None = None
) -> str:
    schools = [f"{school.degree}, {school.school} ({school.end})" for school in master.education]
    # Same fallback as _schools: a student whose resume lists no school would otherwise look
    # graduated, and an enrollment-required internship would be ruled out.
    if not schools and profile is not None and profile.education is not None:
        edu = profile.education
        if edu.graduation is not None:
            schools = [f"{edu.degree}, {edu.school} ({edu.graduation:%B %Y})"]
    experience = _experience(master, profile, today or datetime.now(UTC).date())
    lines = [experience] if experience else schools
    if profile is not None:
        auth = profile.work_authorization
        if auth.us_citizen is not None:
            lines.append("US citizen" if auth.us_citizen else "Not a US citizen")
        if auth.authorized_us and not (auth.needs_sponsorship_now or auth.needs_sponsorship_future):
            lines.append("Authorized to work in the US without sponsorship")
        if auth.clearance is not None:
            lines.append(f"Clearance: {_CLEARANCE[auth.clearance]}")
    if experience:
        lines += schools
    lines += [f"{e.role} at {e.org} ({e.start} to {e.end})" for e in master.experience]
    lines += [
        f"Project: {p.name}" + (f" ({', '.join(p.tech)})" if p.tech else "")
        for p in master.projects
    ]
    lines += [f"{group}: {', '.join(items)}" for group, items in master.skills.items()]
    return "\n".join(lines)


async def score_fit(
    llm: LLM,
    model: str,
    *,
    prefs: Preferences,
    candidate: str,
    job: Job,
    company: str,
    internship: bool = False,
    today: date | None = None,
) -> FitScore:
    day = today or datetime.now(UTC).date()
    description = (job.description or "(the alert gave no description)")[:MAX_DESCRIPTION_CHARS]
    # The title and location come from the same stranger as the description.
    posting = untrusted(
        f"Title: {job.title}\nCompany: {company}\n"
        f"Location: {job.location or 'unknown'} ({job.workplace})\n\n{description}",
        source="job posting",
    )
    if internship:
        posting = f"{posting}\n\n{INTERNSHIP_NOTE}"
    fit = await llm.structured(
        system=SYSTEM.format(
            preferences=describe_preferences(prefs),
            candidate=candidate,
            today=f"{day:%B} {day.day}, {day.year}",
            untrusted_note=UNTRUSTED_NOTE,
        ),
        messages=[{"role": "user", "content": posting}],
        schema=FitScore,
        model=model,
        cache_system=True,
    )
    reasons = []
    if fit.part_time and not prefs.part_time_ok:
        reasons.append("part-time role")
    if fit.date_clash:
        reasons.append(fit.date_clash_note.strip() or "date clash with their graduation date")
    if fit.hard_blocker:
        reasons.append(fit.hard_blocker_note.strip() or "a requirement they can't meet")
    if not reasons:
        return fit
    capped = min(fit.score, prefs.min_fit_score / RULED_OUT_DIVISOR)
    return fit.model_copy(
        update={
            "score": capped,
            "red_flags": [*fit.red_flags, *reasons],
            "uncapped": fit.score if capped < fit.score else None,
        }
    )
