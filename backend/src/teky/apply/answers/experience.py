"""A plain "how many years of experience do you have?" is answered from the work the profile
records: the one option that plainly covers that many months, or whole years rounded down in a
box. Any question that names a tool or a field, or a count no single option covers, is his to
word."""

import re
from collections.abc import Callable, Sequence
from datetime import date

from teky.apply.answers.bank import bank_answer
from teky.apply.answers.remember import remembered
from teky.apply.entries import _MONTH, month_index, month_of, months_held
from teky.apply.form import FormField
from teky.apply.profile import BankAnswer, WorkPeriod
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
_DASH = r"(?:-|\u2013|\u2014|to)"
_RANGE = re.compile(rf"^\s*(\d+)\s*{_DASH}\s*(\d+)\s*{_UNIT}?\s*$", re.IGNORECASE)
_BELOW = re.compile(
    rf"^\s*(?:less\s+than|under|fewer\s+than|<)\s*(\d+)\s*{_UNIT}?\s*$", re.IGNORECASE
)
_OR_MORE = re.compile(rf"^\s*(\d+)\s*(?:\+|or\s+more)\s*{_UNIT}?\s*$", re.IGNORECASE)
_AT_LEAST = re.compile(rf"^\s*at\s+least\s+(\d+)\s*{_UNIT}?\s*$", re.IGNORECASE)
_MORE_THAN = re.compile(rf"^\s*more\s+than\s+(\d+)\s*{_UNIT}?\s*$", re.IGNORECASE)


def _asks_years(label: str) -> bool:
    words = label.split()
    return (
        bool({"year", "years"} & set(words))
        and "experience" in words
        and set(words) <= _PLAIN_WORDS
    )


def _one_month(text: str) -> date | None:
    # month_of takes the first month it finds, so 'May - Aug 2025, May' would read as Aug 2025.
    return month_of(text) if _MONTH.fullmatch(text.strip()) else None


def experience_months(
    master: MasterResume | None, today: date, work_history: Sequence[WorkPeriod] = ()
) -> int | str:
    """Months of work, each month once however many jobs cover it, up to today. An entry's
    work-history terms count instead of its text dates, which can span a gap. The reason it
    can't say, when it can't."""
    if master is None or not master.experience:
        return "the resume lists no experience"
    now = month_index(today)
    worked: set[int] = set()
    for entry in master.experience:
        terms = [p for p in work_history if p.entry == entry.id]
        if terms:
            for p in terms:
                first = month_index(p.start)
                last = now if p.end is None else month_index(p.end)
                if last < first:
                    return f"a work history term ends before it starts: {entry.org!r}"
                worked.update(months_held(first, last, now))
            continue
        start = _one_month(entry.start)
        if start is None:
            return f"a resume date can't be read: {entry.start!r}"
        present = entry.end.strip().lower() == "present"
        end = today if present else _one_month(entry.end)
        if end is None:
            return f"a resume date can't be read: {entry.end!r}"
        if end < start:
            return f"a resume entry ends before it starts: {entry.start!r} to {entry.end!r}"
        worked.update(months_held(month_index(start), month_index(end), now))
    return len(worked)


def _months(number: str, unit: str | None) -> int:
    return int(number) * (1 if unit and unit.lower().startswith("m") else 12)


def _covers(option: str, total: int) -> bool:
    """Both ends of a range count, so exactly 12 months fits '0-1 year' and '1-2 years' alike."""
    if hit := _RANGE.match(option):
        low, high, unit = hit.groups()
        return _months(low, unit) <= total <= _months(high, unit)
    if hit := _BELOW.match(option):
        return total < _months(*hit.groups())
    if hit := _OR_MORE.match(option) or _AT_LEAST.match(option):
        return total >= _months(*hit.groups())
    if hit := _MORE_THAN.match(option):
        return total > _months(*hit.groups())
    return False


def _lower_end(option: str) -> int:
    """Months an option starts at; 'more than 2 years' starts above 24."""
    if hit := _RANGE.match(option):
        return _months(hit.group(1), hit.group(3))
    if hit := _OR_MORE.match(option) or _AT_LEAST.match(option):
        return _months(*hit.groups())
    if hit := _MORE_THAN.match(option):
        return _months(*hit.groups()) + 1
    return 0


# A typed number is a sharper claim than a picked range: work outside the role isn't relevant.
_NARROWER = frozenset(["relevant", "related", "role", "position", "job", "opportunity", "paid"])


def _typed_years(
    field: FormField,
    total: int,
    *,
    saved: Callable[[], Answer | None],
    stop: Callable[[str], Answer | Unanswered],
) -> Answer | Unanswered:
    # A dropdown whose rows weren't read, a date or a file isn't a box for a count.
    if field.kind not in ("text", "textarea"):
        return stop("years of experience needs an option to pick from the resume's dates")
    note = norm(field.help_text or "")
    if extra := set(note.split()) - _PLAIN_WORDS:
        return stop(f"the box's note asks something narrower: {' '.join(sorted(extra))}")
    words = f"{norm(field.label)} {note}"
    # Whole years rounded down, so a typed count never overstates the resume.
    years = total // 12
    # Internship or unrelated months may be in the count, so only zero is safe.
    if years > 0 and (_NARROWER & set(words.split()) or "full time" in words):
        return stop(
            f"the question asks for full-time, paid or relevant work; {years} years from "
            f"{total} months is his to say"
        )
    # What he typed in review for this exact wording is his own way of putting it.
    return saved() or Answer(
        field_key=field.key,
        value=str(years),
        source="resume",
        confidence=DETERMINISTIC_CONFIDENCE,
        rationale=f"about {total} months of work on his profile, in whole years",
    )


def years_answer(
    field: FormField,
    master: MasterResume | None,
    work_history: Sequence[WorkPeriod] = (),
    bank: Sequence[BankAnswer] = (),
    company: str | None = None,
    *,
    today: date | None = None,
) -> Answer | Unanswered | None:
    """None when the question isn't the plain one."""
    label = norm(field.label)
    if not _asks_years(label):
        return None

    def stop(reason: str) -> Answer | Unanswered:
        # What he remembered in review for this exact wording still beats stopping.
        return bank_answer(field, remembered(bank), company) or Unanswered(
            field_key=field.key, reason=reason
        )

    total = experience_months(master, today or date.today(), work_history)
    if isinstance(total, str):
        return stop(total)
    if not field.is_choice:
        return _typed_years(
            field, total, saved=lambda: bank_answer(field, remembered(bank), company), stop=stop
        )
    fitting = [o for o in field.options if not is_placeholder(o) and _covers(o, total)]
    if len(fitting) != 1:
        return stop(f"{len(fitting)} options fit the {total} months on the resume")
    option = fitting[0]
    # Internship months aren't full-time or paid years, so only an option from zero is safe.
    if ("paid" in label.split() or "full time" in label) and _lower_end(option) > 0:
        return stop(
            f"the question asks for full-time or paid work; {option!r} from {total} months "
            "is his to pick"
        )
    return Answer(
        field_key=field.key,
        value=[option] if field.kind == "checkbox" else option,
        source="resume",
        confidence=DETERMINISTIC_CONFIDENCE,
        rationale=f"about {total} months of work on his profile",
        exact_name=True,
    )
