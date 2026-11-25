"""A plain "how many years of experience do you have?" is answered from the resume's dates, and
only when that is under a year and an option plainly covers it. A longer career, or any
question that names a tool or a field, is his to word."""

import re
from collections.abc import Sequence
from datetime import date

from teky.apply.answers.bank import bank_answer
from teky.apply.answers.remember import remembered
from teky.apply.entries import month_of
from teky.apply.form import FormField
from teky.apply.profile import BankAnswer
from teky.apply.sheet import DETERMINISTIC_CONFIDENCE, Answer, Unanswered, is_placeholder, norm
from teky.resume.models import MasterResume

# Any other word ("python", "software", "at least 2") means the question is about something
# narrower than his whole work history.
_PLAIN_WORDS = frozenset(
    [
        "how",
        "many",
        "years",
        "year",
        "of",
        "relevant",
        "related",
        "total",
        "overall",
        "professional",
        "work",
        "working",
        "full",
        "time",
        "paid",
        "experience",
        "do",
        "does",
        "you",
        "have",
        "the",
        "to",
        "this",
        "position",
        "role",
        "job",
        "opportunity",
        "in",
        "for",
        "what",
        "is",
        "your",
        "please",
        "select",
        "indicate",
        "number",
        "level",
    ]
)
_UNIT = r"(years?|yrs?|months?|mos?)"
_RANGE = re.compile(rf"^\s*0\s*(?:-|\u2013|\u2014|to)\s*(\d+)\s*{_UNIT}?\s*$", re.IGNORECASE)
_BELOW = re.compile(
    rf"^\s*(?:less\s+than|under|fewer\s+than|<)\s*(\d+)\s*{_UNIT}?\s*$", re.IGNORECASE
)


def _asks_years(label: str) -> bool:
    words = label.split()
    return (
        bool({"year", "years"} & set(words))
        and "experience" in words
        and set(words) <= _PLAIN_WORDS
    )


def experience_months(master: MasterResume | None, today: date) -> int | str:
    """Months of work on the resume, each month once however many jobs cover it, up to today.
    The reason it can't say, when it can't."""
    if master is None or not master.experience:
        return "the resume lists no experience"
    this_month = (today.year, today.month)
    worked: set[tuple[int, int]] = set()
    for entry in master.experience:
        start = month_of(entry.start)
        if start is None:
            return f"a resume date can't be read: {entry.start!r}"
        end = today if entry.end.strip().lower() == "present" else month_of(entry.end, last=True)
        if end is None:
            return f"a resume date can't be read: {entry.end!r}"
        if end < start:
            return f"a resume entry ends before it starts: {entry.start!r} to {entry.end!r}"
        year, month = start.year, start.month
        while (year, month) <= min((end.year, end.month), this_month):
            worked.add((year, month))
            year, month = (year, month + 1) if month < 12 else (year + 1, 1)
    return len(worked)


def _months(number: str, unit: str | None) -> int:
    return int(number) * (1 if unit and unit.lower().startswith("m") else 12)


def _covers(option: str, total: int) -> bool:
    if hit := _RANGE.match(option):
        return total <= _months(*hit.groups())
    if hit := _BELOW.match(option):
        return total < _months(*hit.groups())
    return False


def years_answer(
    field: FormField,
    master: MasterResume | None,
    bank: Sequence[BankAnswer] = (),
    company: str | None = None,
    today: date | None = None,
) -> Answer | Unanswered | None:
    """None when the question isn't the plain one."""
    if not _asks_years(norm(field.label)):
        return None

    def stop(reason: str) -> Answer | Unanswered:
        # What he remembered in review for this exact wording still beats stopping.
        return bank_answer(field, remembered(bank), company) or Unanswered(
            field_key=field.key, reason=reason
        )

    total = experience_months(master, today or date.today())
    if isinstance(total, str):
        return stop(total)
    if total >= 12:
        return stop(f"about {total} months on the resume; how many years is yours to pick")
    if not field.is_choice:
        return stop("years of experience needs an option to pick from the resume's dates")
    fitting = [o for o in field.options if not is_placeholder(o) and _covers(o, total)]
    if len(fitting) != 1:
        return stop(f"{len(fitting)} options fit the {total} months on the resume")
    option = fitting[0]
    return Answer(
        field_key=field.key,
        value=[option] if field.kind == "checkbox" else option,
        source="resume",
        confidence=DETERMINISTIC_CONFIDENCE,
        rationale=f"about {total} months of work on the resume",
        exact_name=True,
    )
