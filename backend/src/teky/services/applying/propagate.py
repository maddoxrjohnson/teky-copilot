"""His answer to one question, copied onto the same question still open on his other waiting
forms. The stored forms are patched rather than prepared again: an approval fills exactly what's
on them, and another prepare would reopen the browser and could change other answers. Groups come
from the verdicts already cached, so no model is asked here."""

import asyncio
import uuid
from collections.abc import Collection

from pydantic import Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from teky.apply.answers.questionnaire import names_company
from teky.apply.form import FormField
from teky.apply.profile import Profile, Schema
from teky.apply.sheet import Answer, FileRef, Reused, is_placeholder
from teky.db.models import Application
from teky.domain.applications import ApplicationStatus
from teky.domain.enums import EntityType
from teky.services.applying.prepared_forms import form_fields, form_sheet, get_prepared, store_sheet
from teky.services.applying.types import DRY_RUN_REASON, InvalidAnswer
from teky.services.events import record_event
from teky.services.open_questions import (
    OpenEntry,
    entry,
    grouped,
    open_fields,
    option_key,
    waiting_forms,
)

LOCKED = "being edited, try again"
OPTIONS_DIFFER = "options differ"
DRY_RUN_CHECKED = "already checked in a dry run; change it there"
CAPTCHA_HELD = "already submitted into a CAPTCHA; finish it there"

type Value = str | list[str]


class CopiedTo(Schema):
    application_id: uuid.UUID
    company: str
    field_key: str


class NotCopied(CopiedTo):
    why: str


class Propagated(Schema):
    filled: list[CopiedTo] = Field(default_factory=list)
    skipped: list[NotCopied] = Field(default_factory=list)

    def __add__(self, other: "Propagated") -> "Propagated":
        return Propagated(filled=self.filled + other.filled, skipped=self.skipped + other.skipped)


class UnknownGroup(Exception):
    def __init__(self, group: str) -> None:
        super().__init__(f"no open question in group {group!r}")


async def propagate(
    session: AsyncSession,
    app: Application,
    field_key: str,
    profile: Profile,
    min_confidence: float,
    *,
    by_meaning: bool = True,
) -> Propagated:
    """After he answered field_key on app (which edit_answers holds locked): the same answer on
    every other waiting form where that question is still open. Nothing when the question may
    not be reused, he cleared it, or his answer names the company."""
    rows = await waiting_forms(session, [app.id])
    if not rows:
        return Propagated()
    _, company, title, fields, sheet = rows[0]
    field = next((f for f in fields if f.key == field_key), None)
    answer = sheet.answer_for(field_key)
    if (
        field is None
        or answer is None
        or answer.source != "human"
        or isinstance(answer.value, FileRef)
    ):
        return Propagated()
    if not _given(answer.value) or any(names_company(v, company) for v in _picks(answer.value)):
        return Propagated()
    source = await asyncio.to_thread(entry, app.id, company, title, field, answer, profile=profile)
    if source.barred is not None:
        return Propagated()
    [group] = await grouped(session, [source], by_meaning=by_meaning)
    found = await _members(
        session, group, profile, min_confidence, besides=app.id, by_meaning=by_meaning
    )
    result = await _copy(
        session,
        found,
        group=group,
        value=answer.value,
        reused=Reused(wording=field.label, how="copied", from_application=app.id, company=company),
        rationale=f"your answer, copied from {company}'s application",
        profile=profile,
        min_confidence=min_confidence,
        by_meaning=by_meaning,
    )
    if result.filled or result.skipped:
        record_event(
            session,
            EntityType.APPLICATION,
            app.id,
            "answers_propagated",
            {
                "field": field_key,
                "filled": [
                    {"application_id": str(f.application_id), "field_key": f.field_key}
                    for f in result.filled
                ],
                "skipped": [
                    {
                        "application_id": str(s.application_id),
                        "field_key": s.field_key,
                        "why": s.why,
                    }
                    for s in result.skipped
                ],
            },
        )
    return result


async def answer_group(
    session: AsyncSession,
    group: str,
    value: Value,
    profile: Profile,
    min_confidence: float,
    *,
    by_meaning: bool = True,
) -> Propagated:
    """His answer from the questions page, on every open field of one group."""
    found = await _members(session, group, profile, min_confidence, by_meaning=by_meaning)
    if not found:
        raise UnknownGroup(group)
    field = found[0].field
    if not _given(value):
        raise InvalidAnswer(f"{field.label}: an answer is needed")
    if field.kind != "checkbox" and not isinstance(value, str):
        raise InvalidAnswer(f"{field.label}: takes one answer, not a list")
    # Written for one company, so it fits none of the others; which one isn't known here.
    named = next(
        (
            o.item.company
            for o in found
            if any(names_company(v, o.item.company) for v in _picks(value))
        ),
        None,
    )
    if named is not None:
        return Propagated(skipped=[_not(o, f"the answer names {named}") for o in found])
    return await _copy(
        session,
        found,
        group=group,
        value=value,
        reused=Reused(wording=field.label, how="copied"),
        rationale="your answer, from the questions page",
        profile=profile,
        min_confidence=min_confidence,
        by_meaning=by_meaning,
    )


async def _members(
    session: AsyncSession,
    group: str,
    profile: Profile,
    min_confidence: float,
    *,
    besides: uuid.UUID | None = None,
    only: Collection[uuid.UUID] | None = None,
    by_meaning: bool,
) -> list[OpenEntry]:
    rows = await waiting_forms(session, only)
    found = await asyncio.to_thread(open_fields, rows, profile, min_confidence)
    mine = [o for o in found if o.item.application_id != besides]
    return (await grouped(session, mine, by_meaning=by_meaning)).get(group, [])


async def _copy(
    session: AsyncSession,
    found: list[OpenEntry],
    *,
    group: str,
    value: Value,
    reused: Reused,
    rationale: str,
    profile: Profile,
    min_confidence: float,
    by_meaning: bool,
) -> Propagated:
    if not found:
        return Propagated()
    ids = sorted({o.item.application_id for o in found})
    # In id order and never waiting on a lock, so two edits copying at once can't deadlock.
    locked = set(
        await session.scalars(
            select(Application.id)
            .where(Application.id.in_(ids))
            .order_by(Application.id)
            .with_for_update(skip_locked=True)
        )
    )
    skipped = [_not(o, LOCKED) for o in found if o.item.application_id not in locked]
    # He already saw these filled in on the site; a change behind that would go unchecked.
    checked = set(
        await session.scalars(
            select(Application.id).where(
                Application.id.in_(locked),
                Application.status == ApplicationStatus.NEEDS_HUMAN,
                Application.failure_reason == DRY_RUN_REASON,
            )
        )
    )
    skipped += [_not(o, DRY_RUN_CHECKED) for o in found if o.item.application_id in checked]
    locked -= checked
    held = set(
        await session.scalars(
            select(Application.id).where(
                Application.id.in_(locked), Application.status == ApplicationStatus.CAPTCHA
            )
        )
    )
    skipped += [_not(o, CAPTCHA_HELD) for o in found if o.item.application_id in held]
    locked -= held
    # Read again under the lock: a form may have been approved, prepared again or answered since.
    fresh = (
        await _members(session, group, profile, min_confidence, only=locked, by_meaning=by_meaning)
        if locked
        else []
    )
    filled: list[CopiedTo] = []
    by_app: dict[uuid.UUID, list[Answer]] = {}
    for one in fresh:
        fitted = _fitted(one.field, value)
        if fitted is None:
            skipped.append(_not(one, OPTIONS_DIFFER))
            continue
        by_app.setdefault(one.item.application_id, []).append(
            Answer(
                field_key=one.field.key,
                value=fitted,
                source="human",
                confidence=1.0,
                rationale=rationale,
                reused=reused,
            )
        )
        filled.append(CopiedTo(**one.item.model_dump(include=set(CopiedTo.model_fields))))
    for app_id, answers in by_app.items():
        await _store(session, app_id, answers, reused.from_application)
    return Propagated(filled=filled, skipped=skipped)


def _not(one: OpenEntry, why: str) -> NotCopied:
    return NotCopied(**one.item.model_dump(include=set(CopiedTo.model_fields)), why=why)


def _picks(value: Value) -> list[str]:
    return [value] if isinstance(value, str) else value


def _given(value: Value) -> bool:
    return any(v.strip() for v in _picks(value))


def _option(options: list[str], value: str) -> str | None:
    if value in options:
        return value
    same = [o for o in options if option_key(o) == option_key(value)]
    return same[0] if len(same) == 1 else None


def _fitted(field: FormField, value: Value) -> Value | None:
    """The value in this form's own spelling of its options; None when one isn't among them."""
    if not field.is_choice:
        return value if isinstance(value, str) else None
    options = [o for o in field.options if not is_placeholder(o)]
    if field.kind != "checkbox":
        return _option(options, value) if isinstance(value, str) else None
    fitted = [_option(options, v) for v in _picks(value)]
    return None if None in fitted else [f for f in fitted if f is not None]


async def _store(
    session: AsyncSession,
    app_id: uuid.UUID,
    copies: list[Answer],
    source: uuid.UUID | None,
) -> None:
    form = await get_prepared(session, app_id)
    assert form is not None
    sheet = form_sheet(form)
    keys = {a.field_key for a in copies}
    answers = [a for a in sheet.answers if a.field_key not in keys] + copies
    unanswered = [u for u in sheet.unanswered if u.field_key not in keys]
    store_sheet(form, [f.key for f in form_fields(form)], answers, unanswered)
    record_event(
        session,
        EntityType.APPLICATION,
        app_id,
        "answers_edited",
        {
            "fields": sorted(keys),
            "actor": "copied",
            "from_application": None if source is None else str(source),
        },
    )
