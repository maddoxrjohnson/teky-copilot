import re
from datetime import date
from pathlib import Path
from typing import Literal, Self

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from teky.resume.models import MasterResume


class ProfileError(Exception):
    pass


class ProfileMissing(ProfileError):
    pass


class Schema(BaseModel):
    # Responses carry every field, defaults included, so client types mark none optional.
    model_config = ConfigDict(
        extra="forbid", frozen=True, json_schema_serialization_defaults_required=True
    )


class LegalName(Schema):
    first: str = Field(min_length=1)
    middle: str | None = None
    last: str = Field(min_length=1)


class Address(Schema):
    street: str | None = None
    city: str
    state: str
    zip: str | None = None
    country: str = "United States"


class Links(Schema):
    linkedin: str | None = None
    github: str | None = None
    portfolio: str | None = None


Clearance = Literal["none", "willing", "secret", "top_secret"]


class WorkAuthorization(Schema):
    authorized_us: bool
    needs_sponsorship_now: bool
    needs_sponsorship_future: bool
    # Most clearance roles need a citizen; "willing" means able and happy to get one.
    us_citizen: bool | None = None
    clearance: Clearance | None = None


class SalaryRange(Schema):
    min: int = Field(ge=0)
    max: int = Field(ge=0)
    currency: str = "USD"

    @model_validator(mode="after")
    def _ordered(self) -> Self:
        if self.min > self.max:
            raise ValueError("salary min is above max")
        return self


class ProfileEducation(Schema):
    school: str
    # Other names the school goes by on application forms, taken only where a list has one
    # word for word.
    other_names: list[str] = []
    degree: str
    major: str | None = None
    gpa: str | None = None
    # Given only where a form requires it; an optional GPA box is left empty.
    gpa_only_when_required: bool = False
    start: date | None = None
    graduation: date | None = None


class Language(Schema):
    name: str
    fluent: bool = True
    native: bool = False


class WorkPeriod(Schema):
    """One stretch at a job on the master resume, for forms that want a From and To per entry:
    a summer internship held twice is two."""

    entry: str
    start: date
    # None while it's the current job.
    end: date | None = None


Gender = Literal["male", "female", "non_binary", "decline"]
Race = Literal[
    "american_indian",
    "asian",
    "black",
    "hispanic",
    "pacific_islander",
    "white",
    "two_or_more",
    "decline",
]
Hispanic = Literal["yes", "no", "decline"]
Veteran = Literal["not_veteran", "protected_veteran", "decline"]
Disability = Literal["yes", "no", "decline"]


class EEO(Schema):
    gender: Gender = "decline"
    race: Race = "decline"
    hispanic_latino: Hispanic = "decline"
    veteran: Veteran = "decline"
    disability: Disability = "decline"


AnswerKind = Literal["text", "yes_no", "choice", "number"]


class BankAnswer(Schema):
    patterns: list[str] = Field(min_length=1)
    answer: str = Field(min_length=1)
    kind: AnswerKind = "text"
    # Set when saved from the answers page: the id of the question it answers.
    question: str | None = None
    # Remembered from a form in review: it answers only that exact wording, not any question
    # sharing its words, as the hand-written ones do.
    strict: bool = False
    # An ATS system field it answers, matched on the field's key, not its wording.
    field: str | None = None


class Profile(Schema):
    legal_name: LegalName
    preferred_name: str | None = None
    email: str
    phone: str
    address: Address
    links: Links = Links()
    work_authorization: WorkAuthorization
    earliest_start: date | None = None
    willing_to_relocate: bool = False
    salary_expectation: SalaryRange | None = None
    # Left out, it comes from the first school in the master resume.
    education: ProfileEducation | None = None
    # Keyed by the school's name as the resume spells it; used only while that is the resume's
    # current school, so a resume edit never leaves stale facts behind.
    school_other_names: dict[str, list[str]] = {}
    # Left out, each job on the master resume is one entry, its dates read off the resume.
    work_history: list[WorkPeriod] = []
    languages: list[Language] = []
    eeo: EEO = EEO()
    answer_bank: list[BankAnswer] = []
    # Questions from the answers page left for each form to stop on.
    ask_each_time: list[str] = []

    @property
    def full_name(self) -> str:
        return f"{self.legal_name.first} {self.legal_name.last}"


_MONTHS = {
    name: number
    for number, names in enumerate(
        [
            ("jan", "january"),
            ("feb", "february"),
            ("mar", "march"),
            ("apr", "april"),
            ("may",),
            ("jun", "june"),
            ("jul", "july"),
            ("aug", "august"),
            ("sep", "sept", "september"),
            ("oct", "october"),
            ("nov", "november"),
            ("dec", "december"),
        ],
        start=1,
    )
    for name in names
}


def _month_year(text: str) -> date | None:
    # Resumes often write the end of a degree still underway as "Expected May 2027".
    found = [m for m in re.finditer(r"([A-Za-z]+)\.?\s+(\d{4})\b", text) if m[1].lower() in _MONTHS]
    # In "Aug 2023 - Present" the only date is the start.
    if not found or re.search(r"\b(present|current|now|ongoing)\b", text, re.IGNORECASE):
        return None
    return date(int(found[-1][2]), _MONTHS[found[-1][1].lower()], 1)


def major_of(degree: str) -> str | None:
    found = re.search(r"\bin\s+(.+?)\s*(?:[,;|(]|\bwith\b|\bminor\b|$)", degree, re.IGNORECASE)
    return found.group(1).strip(" -/\u2013") if found else None


def resolve_education(profile: Profile, master: MasterResume | None) -> ProfileEducation | None:
    if profile.education or not master or not master.education:
        return profile.education
    school = master.education[0]
    return ProfileEducation(
        school=school.school,
        degree=school.degree,
        major=major_of(school.degree),
        gpa=school.gpa,
        graduation=_month_year(school.end),
    )


def load_profile(path: Path) -> Profile:
    if not path.is_file():
        raise ProfileMissing(f"no profile at {path}; copy profile.example.yaml there and edit it")
    try:
        return Profile.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))
    except (OSError, UnicodeDecodeError, yaml.YAMLError, ValidationError) as exc:
        raise ProfileError(f"{path} is invalid: {exc}") from exc
