import re
import uuid
from collections import Counter
from collections.abc import Iterator
from functools import cached_property
from pathlib import Path
from typing import Self

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

# `like this` marks a code span: monospace on the page, plain text everywhere else.
CODE_SPAN = re.compile(r"`([^`]+)`")


def plain_text(text: str) -> str:
    return CODE_SPAN.sub(r"\1", text)


_MONTH_YEAR = re.compile(
    r"(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+\d{4}", re.IGNORECASE
)


class Schema(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Fact(Schema):
    id: str = Field(min_length=1)
    text: str = Field(min_length=1)
    tags: list[str] = []


class Link(Schema):
    label: str
    url: str


class Contact(Schema):
    name: str
    email: str
    phone: str | None = None
    location: str | None = None
    links: list[Link] = []


class Education(Schema):
    school: str
    degree: str
    location: str | None = None
    start: str | None = None
    # Only fills application forms' start date boxes; the resume never prints it.
    form_start: str | None = None
    end: str
    gpa: str | None = None
    coursework: list[Fact] = []

    @field_validator("form_start")
    @classmethod
    def _month_and_year(cls, value: str | None) -> str | None:
        # Forms read only a month name and year, so anything else would stop them silently.
        if value is not None and not _MONTH_YEAR.fullmatch(value.strip()):
            raise ValueError(f"form_start must be a month and year like 'Aug 2023', not {value!r}")
        return value


class Experience(Schema):
    id: str
    org: str
    role: str
    location: str | None = None
    start: str
    end: str = "Present"
    bullets: list[Fact] = Field(min_length=1)


PROJECTS = "Projects"


class Project(Schema):
    id: str
    name: str
    tech: list[str] = []
    link: Link | None = None
    start: str | None = None
    end: str | None = None
    # The heading it goes under, so course projects can sit apart from the rest.
    section: str = PROJECTS
    bullets: list[Fact] = Field(min_length=1)


type Entry = Experience | Project


class MasterResume(Schema):
    model_config = ConfigDict(ignored_types=(cached_property,))

    contact: Contact
    education: list[Education] = []
    experience: list[Experience] = []
    projects: list[Project] = []
    skills: dict[str, list[str]] = {}
    extras: dict[str, list[Fact]] = {}
    # Someone years into a career leads with their jobs; a student leads with their degree.
    education_first: bool = True

    @model_validator(mode="after")
    def _ids_are_unique(self) -> Self:
        for kind, ids in (
            ("fact", [fact.id for fact in self._all_facts()]),
            ("entry", [entry.id for entry in self.entries]),
        ):
            if dupes := sorted(i for i, n in Counter(ids).items() if n > 1):
                raise ValueError(f"duplicate {kind} ids: {', '.join(dupes)}")
        return self

    def _all_facts(self) -> Iterator[Fact]:
        for school in self.education:
            yield from school.coursework
        for entry in self.entries:
            yield from entry.bullets
        for facts in self.extras.values():
            yield from facts

    @property
    def entries(self) -> list[Entry]:
        return [*self.experience, *self.projects]

    @cached_property
    def facts(self) -> dict[str, Fact]:
        return {fact.id: fact for fact in self._all_facts()}

    @cached_property
    def entries_by_id(self) -> dict[str, Entry]:
        return {entry.id: entry for entry in self.entries}

    @cached_property
    def extra_sections(self) -> dict[str, str]:
        return {fact.id: title for title, facts in self.extras.items() for fact in facts}


def load_master(path: Path) -> MasterResume:
    return MasterResume.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))


class MasterResumeError(Exception):
    pass


def read_master(path: Path) -> MasterResume:
    # load_master, with every way the file can be missing or unusable as one error.
    try:
        return load_master(path)
    except FileNotFoundError as exc:
        raise MasterResumeError(f"no master resume at {path}") from exc
    except (OSError, UnicodeDecodeError, yaml.YAMLError, ValidationError) as exc:
        raise MasterResumeError(f"can't use the master resume at {path}: {exc}") from exc


class TailoredBullet(Schema):
    fact_id: str
    text: str = Field(min_length=1)


class TailoredEntry(Schema):
    entry_id: str
    bullets: list[TailoredBullet] = Field(min_length=1)


class TailoredResume(Schema):
    """Rank is list order: entries most relevant first, and bullets within an entry likewise."""

    job_id: uuid.UUID | None = None
    entries: list[TailoredEntry]
    skills: dict[str, list[str]]
    # Ids of the extras facts to show, most relevant first; None shows every one in the master.
    extras: list[str] | None = None
    # How much each entry and extras fact matters to the job, 0 to 10. The one-page fit cuts
    # the least relevant first, and falls back to a fixed order without scores.
    relevance: dict[str, int] = {}

    @classmethod
    def from_master(cls, master: MasterResume, job_id: uuid.UUID | None = None) -> Self:
        return cls(
            job_id=job_id,
            entries=[
                TailoredEntry(
                    entry_id=entry.id,
                    bullets=[TailoredBullet(fact_id=f.id, text=f.text) for f in entry.bullets],
                )
                for entry in master.entries
            ],
            skills=master.skills,
            extras=list(master.extra_sections),
        )

    def shown_extras(self, master: MasterResume) -> list[str]:
        return list(master.extra_sections) if self.extras is None else self.extras

    @property
    def bullets(self) -> list[TailoredBullet]:
        return [bullet for entry in self.entries for bullet in entry.bullets]

    @property
    def source_fact_ids(self) -> list[str]:
        return [bullet.fact_id for bullet in self.bullets]


class BulletOutcome(Schema):
    entry_id: str
    fact_id: str
    text: str
    fact_text: str
    rewritten: bool
    # Set when a rewrite broke a guard and the fact's own text went on the page instead.
    fallback_reason: str | None


class TailoredSnapshot(Schema):
    """What tailoring put on the page, bullet by bullet, and what the one-page fit cut."""

    resume: TailoredResume
    bullets: list[BulletOutcome]
    dropped_fact_ids: list[str]
    dropped_entry_ids: list[str]
    # Headings the fit emptied out entirely, such as Course Projects or Leadership.
    dropped_sections: list[str] = []
