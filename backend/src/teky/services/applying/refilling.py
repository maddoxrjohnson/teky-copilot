from collections.abc import Sequence

from playwright.async_api import Page

from teky.apply.adapters.base import (
    Adapter,
    FillReport,
    StepError,
)
from teky.apply.form import CHOICE_KINDS, FormField
from teky.apply.sheet import (
    Answer,
    AnswerSheet,
    Documents,
)
from teky.services.applying.filling import _advance, _fill_growing, _mismatch, _same_question
from teky.services.applying.prepared_forms import missing_required


def with_reviewed_options(
    current: Sequence[FormField], reviewed: Sequence[FormField]
) -> list[FormField]:
    """A dropdown slow to show its options on this visit keeps the ones it showed at review.

    An empty list there means the menu didn't open in time, not that the question changed; the
    pick itself still has to find the reviewed option on the page.
    """
    known = {f.key: f for f in reviewed}

    def merged(field: FormField) -> FormField:
        before = known.get(field.key)
        if field.options or before is None or not before.options or before.kind != field.kind:
            return field
        return field.model_copy(
            update={"options": before.options, "option_keys": before.option_keys}
        )

    return [merged(f) for f in current]


def _safe_to_leave(field: FormField, filled: set[str]) -> bool:
    # An optional box or dropdown that turned up late ("Save my answers for future
    # applications") goes in as it was; a new text box or a picked default could say something
    # nobody reviewed. A required one misread as optional gets the submit refused by the site,
    # and after that click the window can't take it any more.
    return (
        not field.required
        and field.kind in CHOICE_KINDS
        and not field.current_value
        and field.key not in filled
    )


def _refill_problems(
    stored: Sequence[FormField], current: Sequence[FormField], report: FillReport
) -> list[str]:
    """What keeps the refilled page from being the one that was reviewed.

    Keys can come from a field's position on the page, so the same key holding a different
    question means the answers no longer line up.
    """
    known = {f.key: f for f in stored}
    filled = {f.field_key for f in report.fields}
    problems = [
        f"{f.label}: a new field since the form was prepared"
        for f in current
        if f.key not in known and not _safe_to_leave(f, filled)
    ]
    problems += [
        f"{f.label}: the question changed since the form was reviewed"
        for f in current
        if f.key in known and not _same_question(known[f.key], f)
    ]
    problems += [_mismatch(f).detail for f in report.mismatches]
    return problems


async def _refill_page(
    adapter: Adapter,
    page: Page,
    stored: Sequence[FormField],
    sheet: AnswerSheet,
    documents: Documents,
) -> tuple[list[FormField], FillReport]:
    """Fill what's on screen from the reviewed answers, exactly as they were approved."""
    fields = await adapter.fields(page)
    if not (adapter.steps or adapter.grows):
        current = with_reviewed_options(fields, stored)
        report = await adapter.fill(page, sheet.answers, documents, fields=current, exact=True)
        return current, report

    def on(fields: Sequence[FormField]) -> list[Answer]:
        keys = {f.key for f in fields}
        return [a for a in sheet.answers if a.field_key in keys]

    async def fill(batch: list[FormField]) -> tuple[list[FormField], FillReport]:
        reviewed = with_reviewed_options(batch, stored)
        return reviewed, await adapter.fill(
            page, on(reviewed), documents, fields=reviewed, exact=True
        )

    filled, report = await _fill_growing(adapter, page, fields, fill)
    if adapter.steps:
        return filled, report
    # The whole form is on this one page, so an answer whose question never came up is reported
    # here as not on the page, as it is for a form that doesn't grow.
    keys = {f.key for f in filled}
    left = [a for a in sheet.answers if a.field_key not in keys]
    if left:
        more = await adapter.fill(page, left, documents, fields=filled, exact=True)
        report = FillReport(fields=[*report.fields, *more.fields])
    return filled, report


async def _refill(
    adapter: Adapter,
    page: Page,
    stored: Sequence[FormField],
    sheet: AnswerSheet,
    documents: Documents,
) -> list[str]:
    """Fill every page of the form from the reviewed answers, up to the one that submits, and
    say what keeps it from being the form that was approved."""
    known = {f.key: f for f in stored}
    missing = [f"{known[k].label}: still has no answer" for k in missing_required(stored, sheet)]
    seen: set[str] = set()
    while True:
        try:
            current, report = await _refill_page(adapter, page, stored, sheet, documents)
        except StepError as exc:
            return [*missing, str(exc)]
        seen |= {f.key for f in current} | {f.field_key for f in report.fields}
        problems = _refill_problems(stored, current, report)
        problems += await adapter.detect_blockers(page)
        if problems:
            return missing + problems
        moved, problems = await _advance(adapter, page)
        if problems:
            return missing + problems
        if not moved:
            break
    gone = [
        f"{known[a.field_key].label if a.field_key in known else a.field_key}: "
        "no longer on the form"
        for a in sheet.answers
        if a.field_key not in seen
    ]
    return missing + gone
