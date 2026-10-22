import re

from pydantic import BaseModel, Field

from teky.apply.profile import Profile
from teky.ats.resolver import location_agreement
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

SYSTEM = """\
You judge how well a job posting fits one candidate's job search.

Score from 0 to 1:
- 0.8 and up: the role is one of their target titles, at their level, and asks for skills they \
have.
- 0.5 to 0.8: a plausible fit with gaps a recruiter might overlook.
- below 0.5: a different field, a level well above theirs, or requirements they clearly miss.

reasons: the few facts that decided the score. red_flags: anything that would make applying a \
waste of time, such as required years of experience, an unpaid role or a location they can't \
work from. Judge only from what the posting says; leave red_flags empty if none.

How to read the candidate:
- A skill they list is one they know well. One they used in a job counts for more, but never treat \
a listed skill as missing.
- A clearance requirement is only a problem if they can't meet it: a US citizen willing to get \
one meets "able to obtain a clearance"; a clearance the role needs them to hold already, which \
they don't, is a gap.
- Locations are in order of preference. The first is where they most want to be; the others \
are acceptable and cost a little, never a red flag.

PREFERENCES
{preferences}

CANDIDATE
{candidate}

{untrusted_note}
"""


class FitScore(BaseModel):
    score: float = Field(ge=0.0, le=1.0)
    reasons: list[str] = []
    red_flags: list[str] = []


def _mentions(text: str, keyword: str) -> bool:
    pattern = rf"(?<!\w){re.escape(keyword.casefold())}(?!\w)"
    return re.search(pattern, text.casefold()) is not None


def prefilter(prefs: Preferences, job: Job) -> str | None:
    """Return why the job is rejected without asking the LLM, or None if it should be scored."""
    if rejection := excluded_title(prefs, job.title):
        return rejection
    text = f"{job.title}\n{job.description or ''}"
    for keyword in prefs.excluded_keywords.anywhere:
        if _mentions(text, keyword):
            return f"posting mentions {keyword!r}"
    return _location_rejection(prefs, job)


def excluded_title(prefs: Preferences, title: str) -> str | None:
    for keyword in prefs.excluded_keywords.title:
        if _mentions(title, keyword):
            return f"title mentions {keyword!r}"
    return None


def _location_rejection(prefs: Preferences, job: Job) -> str | None:
    remote, _ = location_agreement("Remote", Workplace.REMOTE, job.location, job.workplace)
    if remote == 1.0:
        return None if prefs.remote_ok else "remote, and remote work is off"
    if not prefs.locations:
        return None
    best = max(
        location_agreement(place, Workplace.UNKNOWN, job.location, job.workplace)[0]
        for place in prefs.locations
    )
    return None if best >= LOCATION_PASS else f"{job.location} is not in the preferred locations"


def describe_preferences(prefs: Preferences) -> str:
    places = ", ".join(prefs.locations) or "anywhere"
    lines = [
        f"Target titles: {', '.join(prefs.titles)}",
        f"Locations, most wanted first: {places}; remote "
        + ("welcome" if prefs.remote_ok else "not wanted"),
    ]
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


def describe_candidate(master: MasterResume, profile: Profile | None = None) -> str:
    lines = [f"{school.degree}, {school.school} ({school.end})" for school in master.education]
    if profile is not None:
        auth = profile.work_authorization
        if auth.us_citizen is not None:
            lines.append("US citizen" if auth.us_citizen else "Not a US citizen")
        if auth.authorized_us and not (auth.needs_sponsorship_now or auth.needs_sponsorship_future):
            lines.append("Authorized to work in the US without sponsorship")
        if auth.clearance is not None:
            lines.append(f"Clearance: {_CLEARANCE[auth.clearance]}")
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
) -> FitScore:
    description = (job.description or "(the alert gave no description)")[:MAX_DESCRIPTION_CHARS]
    # The title and location come from the same stranger as the description.
    posting = untrusted(
        f"Title: {job.title}\nCompany: {company}\n"
        f"Location: {job.location or 'unknown'} ({job.workplace})\n\n{description}",
        source="job posting",
    )
    return await llm.structured(
        system=SYSTEM.format(
            preferences=describe_preferences(prefs),
            candidate=candidate,
            untrusted_note=UNTRUSTED_NOTE,
        ),
        messages=[{"role": "user", "content": posting}],
        schema=FitScore,
        model=model,
        cache_system=True,
    )
