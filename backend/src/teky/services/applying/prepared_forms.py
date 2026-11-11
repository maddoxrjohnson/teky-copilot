import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from teky.apply.form import FormField
from teky.apply.profile import Schema
from teky.apply.sheet import (
    Answer,
    AnswerSheet,
    Unanswered,
)
from teky.db.models import (
    Application,
    PreparedForm,
)
from teky.domain.enums import EntityType
from teky.services.applying.types import EDITABLE, AnswerEdit, AnswersLocked, Blocker, InvalidAnswer
from teky.services.events import record_event


def form_fields(form: PreparedForm) -> list[FormField]:
    return [FormField.model_validate(f) for f in form.fields]


def form_sheet(form: PreparedForm) -> AnswerSheet:
    return AnswerSheet(
        answers=[Answer.model_validate(a) for a in form.answers],
        unanswered=[Unanswered.model_validate(u) for u in form.unanswered],
    )


def missing_required(fields: Sequence[FormField], sheet: AnswerSheet) -> list[str]:
    return [f.key for f in fields if f.required and sheet.answer_for(f.key) is None]


def dump_items(items: Sequence[Schema]) -> list[dict[str, Any]]:
    return [item.model_dump(mode="json") for item in items]


def _summary(blockers: Sequence[Blocker]) -> str:
    return "; ".join(b.detail for b in blockers)


async def get_prepared(session: AsyncSession, application_id: uuid.UUID) -> PreparedForm | None:
    form: PreparedForm | None = await session.scalar(
        select(PreparedForm).where(PreparedForm.application_id == application_id)
    )
    return form


def _check_edit(field: FormField, value: str | list[str]) -> str | list[str]:
    if field.kind == "file":
        raise InvalidAnswer(f"{field.label}: documents are attached from the resume, not edited")
    if not field.is_choice:
        if not isinstance(value, str):
            raise InvalidAnswer(f"{field.label}: takes text, not a list")
        return value
    if field.kind == "checkbox":
        picked = [value] if isinstance(value, str) else value
        if unknown := [v for v in picked if v not in field.options]:
            raise InvalidAnswer(f"{field.label}: {unknown} aren't among {field.options}")
        return picked
    if not isinstance(value, str) or value not in field.options:
        raise InvalidAnswer(f"{field.label}: {value!r} isn't one of {field.options}")
    return value


async def edit_answers(
    session: AsyncSession, app: Application, edits: Sequence[AnswerEdit], *, actor: str = "human"
) -> PreparedForm:
    """Replace answers on the prepared form before it's approved; choices must be exact options."""
    await session.refresh(app, with_for_update=True)
    if app.status not in EDITABLE:
        raise AnswersLocked(
            f"application {app.id} is {app.status}; answers are fixed once approved"
        )
    form = await get_prepared(session, app.id)
    if form is None:
        raise AnswersLocked(f"application {app.id} has no prepared form")
    fields = {f.key: f for f in form_fields(form)}
    sheet = form_sheet(form)
    answers = {a.field_key: a for a in sheet.answers}
    unanswered = {u.field_key: u for u in sheet.unanswered}
    for edit in edits:
        field = fields.get(edit.field_key)
        if field is None:
            raise InvalidAnswer(f"the form has no field {edit.field_key!r}")
        if edit.value is None:
            answers.pop(field.key, None)
            unanswered[field.key] = Unanswered(field_key=field.key, reason="cleared by a person")
            continue
        answers[field.key] = Answer(
            field_key=field.key,
            value=_check_edit(field, edit.value),
            source="human",
            confidence=1.0,
            rationale="set by a person in review",
        )
        unanswered.pop(field.key, None)
    order = list(fields)
    kept: list[Answer] = sorted(answers.values(), key=lambda a: order.index(a.field_key))
    left: list[Unanswered] = sorted(unanswered.values(), key=lambda u: order.index(u.field_key))
    form.answers = dump_items(kept)
    form.unanswered = dump_items(left)
    form.edited_at = datetime.now(UTC)
    record_event(
        session,
        EntityType.APPLICATION,
        app.id,
        "answers_edited",
        {"fields": [e.field_key for e in edits], "actor": actor},
    )
    await session.flush()
    return form
