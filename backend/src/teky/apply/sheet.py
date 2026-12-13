"""What a form's answers are made of, and how a value is matched to one of a field's options."""

import re
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from pydantic import Field
from rapidfuzz import fuzz

from teky.apply.profile import Schema

Source = Literal["profile", "resume", "answer_bank", "llm", "default", "human"]

DETERMINISTIC_CONFIDENCE = 0.95

# Between the steps of an answer down a menu's nested lists.
PATH = " > "


def last_step(value: str) -> str:
    return value.rsplit(PATH, 1)[-1].strip()


def plain_answer(kind: str, answer: str) -> str:
    """A saved answer for a field Teky types into or picks from, which can't click down a menu."""
    return answer if kind == "combobox" or PATH not in answer else last_step(answer)


def chosen_value(kind: str, option: str, rest: Sequence[str]) -> str | list[str]:
    """What a picked option answers: only a menu Teky clicks through keeps the steps after it."""
    if kind == "checkbox":
        return [option]
    return PATH.join([option, *rest]) if kind == "combobox" else option


class FileRef(Schema):
    kind: Literal["resume", "cover_letter"]
    path: Path
    # A letter Teky drafted: what it says, so review can read it without opening the file.
    text: str | None = None


class Reused(Schema):
    """Where an answer taken from another question came from: a saved answer to a wording that
    means the same, or his answer copied from another application."""

    wording: str
    how: Literal["meaning", "copied"]
    from_application: uuid.UUID | None = None
    company: str | None = None


class Answer(Schema):
    field_key: str
    value: str | list[str] | FileRef
    source: Source
    confidence: float = Field(ge=0.0, le=1.0)
    rationale: str = ""
    # Other names for the same value (a school's short name): tried, in order, after the value
    # where the list has to be searched for it.
    aliases: list[str] = Field(default_factory=list)
    # A name (a school's) that is only taken where a row is it or an alias word for word.
    exact_name: bool = False
    # A menu whose rows weren't read when scanned is filled only if, opened, these are all it
    # offers: a typed search would hide any others.
    only_among: list[str] = Field(default_factory=list)
    # With only_among: the menu must offer exactly one row, one of those, and that row is picked
    # (the value is only a stand-in, as the row's own wording isn't known before it's opened).
    sole_row: bool = False
    reused: Reused | None = None
    # He asked for this school start to go into his records, once its other half is answered too.
    to_records: bool = False


class Unanswered(Schema):
    field_key: str
    reason: str


class AnswerSheet(Schema):
    answers: list[Answer]
    unanswered: list[Unanswered]

    def answer_for(self, key: str) -> Answer | None:
        return next((a for a in self.answers if a.field_key == key), None)


@dataclass(frozen=True, slots=True)
class Documents:
    resume: Path | None = None
    cover_letter: Path | None = None
    # Where a cover letter drafted for this application may be saved; None means don't draft one.
    drafts_dir: Path | None = None
    tectonic_bin: str = "tectonic"
    tectonic_timeout: float = 180.0


@dataclass(frozen=True, slots=True)
class JobContext:
    title: str
    company: str
    description: str
    # Where Teky saw the job (JobSource values), most recent first.
    platforms: tuple[str, ...] = ()
    location: str | None = None


def norm(text: str) -> str:
    return " ".join(re.sub(r"[^a-z0-9]+", " ", text.lower()).split())


# "Please provide a phone number where we can reach you" is ten words.
SHORT_LABEL_WORDS = 10

PLACEHOLDERS = ("", "select", "select one", "please select", "choose one")


def is_placeholder(option: str) -> bool:
    return norm(option) in PLACEHOLDERS


def has(text: str, phrases: Sequence[str]) -> bool:
    padded = f" {text} "
    return any(f" {phrase} " in padded for phrase in phrases)


def name_key(text: str) -> str:
    return norm(text.replace("&", " and "))


def equal_option(options: Sequence[str], names: Sequence[str]) -> str | None:
    """The option that is one of the names, spelled as it is but for case, punctuation and "&"
    for "and": never one that merely starts the same or is close. Names come in preference order."""
    normed = [(option, name_key(option)) for option in options]
    for name in map(name_key, names):
        if hit := next((o for o, n in normed if n == name), None):
            return hit
    return None


def school_option(rows: Sequence[str], names: Sequence[str]) -> str | None:
    """equal_option, or a school's row with its state system or its own initials beside the
    name ("University at Wexley - SUNY"). Only for all the rows a search for the name brought
    back: another campus is told apart only by seeing it."""
    if hit := equal_option(rows, names):
        return hit
    for name in names:
        tagged = [row for row in rows if tagged_school(row, name)]
        key = name_key(name)
        others = [row for row in rows if row not in tagged and name_key(row).startswith(key)]
        if len(tagged) == 1 and not others:
            return tagged[0]
    return None


# "Lakemont College - SUNY", "CUNY - Lakemont College", "Lakemont University (LU)". Two letters
# in brackets are a state's: "Lakemont College (MO)" is another school.
_TAG = re.compile(
    r"^(?P<before>[A-Z]{2,8})\s+[-\u2013\u2014]\s+(?P<a>.+)$"
    r"|^(?P<b>.+?)\s+[-\u2013\u2014]\s+(?P<after>[A-Z]{2,8})$"
    r"|^(?P<c>.+?)\s*\((?P<own>[A-Z]{3,8})\)$"
)
# Systems that are no campus of their own, so the tag doesn't say which campus it is.
_SYSTEM_TAGS = frozenset({"SUNY", "CUNY"})
_SMALL_WORDS = frozenset({"of", "at", "the", "and", "in", "for"})


def tagged_school(row: str, name: str) -> bool:
    """Whether a row is the named school with its system's or its own initials beside it. Alone
    it can't tell another campus apart: school_option checks the rest of the list for one."""
    name = name_key(name)
    found = _TAG.match(row.strip())
    if not names_a_school(name) or not found:
        return False
    if name_key(found["a"] or found["b"] or found["c"]) != name:
        return False
    tag = found["before"] or found["after"] or found["own"]
    words = name.split()
    initials = {
        "".join(w[0] for w in words).upper(),
        "".join(w[0] for w in words if w not in _SMALL_WORDS).upper(),
    }
    return tag in _SYSTEM_TAGS or tag in initials


_SCHOOL_WORD = re.compile(r"\b(?:universi|college|institut|school|academy|polytechnic|tech\b)")


def names_a_school(text: str) -> bool:
    """Whether a name is an institution's, not a system's alone like "SUNY"."""
    return bool(_SCHOOL_WORD.search(name_key(text)))


def pick_option(
    options: Sequence[str], candidates: Sequence[str], close: bool = True
) -> str | None:
    """The option that says what one of the candidates says: equal, then word prefix, then
    close spelling unless `close` is off. Candidates come first in preference order."""
    normed = [(option, norm(option)) for option in options]
    for candidate in map(norm, candidates):
        if hit := next((o for o, n in normed if n == candidate), None):
            return hit
    for candidate in map(norm, candidates):
        words = candidate.split()
        hits = [o for o, n in normed if n.split()[: len(words)] == words]
        # "No" starts both "No, I won't need sponsorship" and "No, but I will later".
        if len(hits) == 1:
            return hits[0]
    if not close:
        return None
    for candidate in map(norm, candidates):
        scored = [(fuzz.ratio(candidate, n), o) for o, n in normed]
        if scored and (best := max(scored))[0] >= 90:
            return best[1]
    return None
