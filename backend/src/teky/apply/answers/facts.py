import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from typing import Literal

from teky.apply.entries import degree_aliases
from teky.apply.form import FormField
from teky.apply.profile import Profile, ProfileEducation
from teky.apply.sheet import Documents, FileRef, JobContext, Source, is_placeholder, norm
from teky.apply.sheet import has as _has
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


def _yes_or_no(field: FormField) -> bool:
    options = {norm(o) for o in field.options if not is_placeholder(o)}
    return field.is_choice and options == {"yes", "no"}


# Only the direct "do you hold one now" question, with a few words for the level between.
_CLEARANCE_HELD = re.compile(
    r"^(?:do|does) you (?:currently )?(?:have|hold|possess)(?: an?| any(?: type of)?)?"
    r" (?:active |current )?(?:\S+ ){0,4}clearance$"
)
# Wordings that ask about citizenship, eligibility, the past or the job's requirement.
_CLEARANCE_OTHER = (
    "ever",
    "previously",
    "past",
    "had",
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


def _clearance_held(ctx: _Context, field: FormField) -> _Fact:
    # Only "No" is a fact the profile gives: a held clearance's level doesn't say which
    # levels a question accepts, so those are left to the saved answers, the model or a human.
    label = norm(field.label)
    if (
        _yes_or_no(field)
        and _CLEARANCE_HELD.match(label)
        and not _has(label, _CLEARANCE_OTHER)
        and ctx.profile.work_authorization.clearance in ("none", "willing")
    ):
        return _Fact(False)
    return _Fact(None)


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
