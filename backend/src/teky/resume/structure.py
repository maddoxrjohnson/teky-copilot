from dataclasses import dataclass, field
from enum import StrEnum

from teky.resume.models import (
    Entry,
    Fact,
    MasterResume,
    TailoredBullet,
    TailoredEntry,
    TailoredResume,
)


class ViolationKind(StrEnum):
    UNKNOWN_ENTRY = "unknown_entry"
    DUPLICATE_ENTRY = "duplicate_entry"
    UNKNOWN_FACT = "unknown_fact"
    FOREIGN_FACT = "foreign_fact"
    DUPLICATE_FACT = "duplicate_fact"
    UNKNOWN_SKILL = "unknown_skill"
    DUPLICATE_SKILL = "duplicate_skill"
    NEW_NUMBER = "new_number"
    NEW_TERM = "new_term"
    SCOPE = "scope"
    NEGATION = "negation"
    FOREIGN_CONTENT = "foreign_content"
    LENGTH = "length"
    UNSUPPORTED = "unsupported"


# Bullets with these are dropped rather than reverted; they don't belong where they were put.
PLACEMENT = frozenset(
    {
        ViolationKind.UNKNOWN_ENTRY,
        ViolationKind.DUPLICATE_ENTRY,
        ViolationKind.UNKNOWN_FACT,
        ViolationKind.FOREIGN_FACT,
        ViolationKind.DUPLICATE_FACT,
    }
)


@dataclass(frozen=True, slots=True)
class Violation:
    fact_id: str | None
    kind: ViolationKind
    detail: str


@dataclass(frozen=True, slots=True)
class Placed:
    entry: Entry
    fact: Fact
    bullet: TailoredBullet


@dataclass(slots=True)
class Layout:
    entries: list[list[Placed]] = field(default_factory=list)
    skills: dict[str, list[str]] = field(default_factory=dict)
    extras: list[str] | None = None
    relevance: dict[str, int] = field(default_factory=dict)
    violations: list[Violation] = field(default_factory=list)

    @property
    def placed(self) -> list[Placed]:
        return [placed for entry in self.entries for placed in entry]

    def resume(self, tailored: TailoredResume) -> TailoredResume:
        entries = [
            TailoredEntry(entry_id=bullets[0].entry.id, bullets=[p.bullet for p in bullets])
            for bullets in self.entries
        ]
        return tailored.model_copy(
            update={
                "entries": entries,
                "skills": self.skills,
                "extras": self.extras,
                "relevance": self.relevance,
            }
        )


def lay_out(master: MasterResume, tailored: TailoredResume) -> Layout:
    layout = Layout()
    seen_entries: set[str] = set()
    used: set[str] = set()
    for tailored_entry in tailored.entries:
        entry_id = tailored_entry.entry_id
        entry = master.entries_by_id.get(entry_id)
        if entry is None:
            layout.violations.append(
                Violation(None, ViolationKind.UNKNOWN_ENTRY, f"unknown entry {entry_id!r}")
            )
            continue
        if entry_id in seen_entries:
            detail = f"entry {entry_id!r} appears twice"
            layout.violations.append(Violation(None, ViolationKind.DUPLICATE_ENTRY, detail))
            continue
        seen_entries.add(entry_id)
        own = {fact.id: fact for fact in entry.bullets}
        placed: list[Placed] = []
        for bullet in tailored_entry.bullets:
            fact = own.get(bullet.fact_id)
            if fact is None:
                kind = (
                    ViolationKind.FOREIGN_FACT
                    if bullet.fact_id in master.facts
                    else ViolationKind.UNKNOWN_FACT
                )
                detail = f"fact {bullet.fact_id!r} is not a bullet of {entry_id!r}"
                layout.violations.append(Violation(bullet.fact_id, kind, detail))
            # A fact counts where it first appears under its own entry; a later copy is a violation.
            elif fact.id in used:
                detail = f"fact {fact.id!r} is used twice"
                layout.violations.append(Violation(fact.id, ViolationKind.DUPLICATE_FACT, detail))
            else:
                used.add(fact.id)
                placed.append(Placed(entry, fact, bullet))
        if placed:
            layout.entries.append(placed)

    for category, items in tailored.skills.items():
        known = master.skills.get(category)
        if known is None:
            detail = f"unknown skill category {category!r}"
            layout.violations.append(Violation(None, ViolationKind.UNKNOWN_SKILL, detail))
            continue
        if extra := [item for item in items if item not in known]:
            detail = f"skills not in {category!r}: {', '.join(extra)}"
            layout.violations.append(Violation(None, ViolationKind.UNKNOWN_SKILL, detail))
        if len(set(items)) != len(items):
            detail = f"duplicate skills in {category!r}"
            layout.violations.append(Violation(None, ViolationKind.DUPLICATE_SKILL, detail))
        layout.skills[category] = list(dict.fromkeys(item for item in items if item in known))

    _lay_out_extras(master, tailored, layout)
    return layout


def _lay_out_extras(master: MasterResume, tailored: TailoredResume, layout: Layout) -> None:
    if tailored.extras is not None:
        layout.extras = []
        for fact_id in tailored.extras:
            if fact_id in layout.extras:
                detail = f"fact {fact_id!r} is used twice"
                layout.violations.append(Violation(fact_id, ViolationKind.DUPLICATE_FACT, detail))
            elif fact_id in master.extra_sections:
                layout.extras.append(fact_id)
            else:
                kind = (
                    ViolationKind.FOREIGN_FACT
                    if fact_id in master.facts
                    else ViolationKind.UNKNOWN_FACT
                )
                detail = f"fact {fact_id!r} is not an extras item"
                layout.violations.append(Violation(fact_id, kind, detail))

    shown = {placed[0].entry.id for placed in layout.entries}
    shown.update(tailored.shown_extras(master) if layout.extras is None else layout.extras)
    layout.relevance = {unit: score for unit, score in tailored.relevance.items() if unit in shown}


class TailoringError(ValueError):
    def __init__(self, problems: list[str]) -> None:
        super().__init__("; ".join(problems))
        self.problems = problems


def check_tailored(master: MasterResume, tailored: TailoredResume) -> None:
    if violations := lay_out(master, tailored).violations:
        raise TailoringError([violation.detail for violation in violations])
