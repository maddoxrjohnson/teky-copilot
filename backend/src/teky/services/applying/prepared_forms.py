import asyncio
import uuid
from collections.abc import Iterable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import structlog
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from teky.apply.answers.questionnaire import names_company
from teky.apply.answers.remember import remember, remember_field, unrememberable
from teky.apply.answers.system_fields import system_field
from teky.apply.form import FormField
from teky.apply.profile import Schema, load_profile
from teky.apply.sheet import (
    Answer,
    AnswerSheet,
    FileRef,
    Unanswered,
)
from teky.db.models import (
    Application,
    Company,
    Job,
    PreparedForm,
)
from teky.domain.enums import EntityType
from teky.services.applying.types import EDITABLE, AnswerEdit, AnswersLocked, Blocker, InvalidAnswer
from teky.services.events import record_event
from teky.storage.yaml_files import locked, write_yaml

log = structlog.get_logger()

# Why a field he emptied himself is unanswered: left so on purpose, not waiting for an answer.
CLEARED = "cleared by a person"


def form_fields(form: PreparedForm) -> list[FormField]:
    return [FormField.model_validate(f) for f in form.fields]


def form_sheet(form: PreparedForm) -> AnswerSheet:
    return AnswerSheet(
        answers=[Answer.model_validate(a) for a in form.answers],
        unanswered=[Unanswered.model_validate(u) for u in form.unanswered],
    )


def store_sheet(
    form: PreparedForm,
    order: Sequence[str],
    answers: Iterable[Answer],
    unanswered: Iterable[Unanswered],
) -> None:
    kept: list[Answer] = sorted(answers, key=lambda a: order.index(a.field_key))
    left: list[Unanswered] = sorted(unanswered, key=lambda u: order.index(u.field_key))
    form.answers = dump_items(kept)
    form.unanswered = dump_items(left)
    form.edited_at = datetime.now(UTC)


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


async def company_name(session: AsyncSession, application_id: uuid.UUID) -> str:
    return (
        await session.execute(
            select(Company.name)
            .join(Job, Job.company_id == Company.id)
            .join(Application, Application.job_id == Job.id)
            .where(Application.id == application_id)
        )
    ).scalar_one()


def _rememberable(field: FormField, value: str | list[str], company: str) -> str:
    if (why := unrememberable(field, company)) is not None:
        raise InvalidAnswer(f"{field.label}: can't be saved for next time, as {why}")
    picked = [value] if isinstance(value, str) else value
    if len(picked) != 1 or not picked[0].strip():
        raise InvalidAnswer(f"{field.label}: only a single answer can be saved for next time")
    if names_company(picked[0], company):
        raise InvalidAnswer(
            f"{field.label}: the answer names {company}, so it can't be used for other jobs"
        )
    return picked[0].strip()


def _remember(path: Path, answers: Sequence[tuple[FormField, str, bool]], company: str) -> None:
    # Two saves at once would each write back the profile without the other's answer.
    with locked(path):
        profile = load_profile(path)
        bank = profile.answer_bank
        for field, answer, replace in answers:
            if (system := system_field(field)) is not None:
                bank = remember_field(
                    bank, system, field.label, answer, replace=replace, options=field.options
                )
            else:
                bank = remember(
                    bank, field.label, answer, "choice" if field.is_choice else "text", company
                )
        write_yaml(path, profile.model_copy(update={"answer_bank": bank}))


def _drafted_letter(answer: Answer) -> Path | None:
    value = answer.value
    if answer.source != "llm" or not isinstance(value, FileRef) or value.kind != "cover_letter":
        return None
    return value.path


def remove_drafted_letters(paths: Sequence[Path], artifacts_dir: Path) -> None:
    """Delete the files of cover letters Teky drafted, but only ones inside the artifacts folder:
    the path is stored data, and clearing an answer must not delete just any file. A file that
    can't be deleted is logged and left, since the edit it followed is already saved."""
    root = artifacts_dir.resolve()
    for path in paths:
        try:
            target = path.resolve()
            if target.is_relative_to(root) and target.is_file():
                target.unlink()
        except OSError:
            log.warning("prepared_forms.letter_not_removed", path=str(path), exc_info=True)


async def edit_answers(
    session: AsyncSession,
    app: Application,
    edits: Sequence[AnswerEdit],
    *,
    actor: str = "human",
    profile_path: Path | None = None,
    cleared_letters: list[Path] | None = None,
) -> PreparedForm:
    """Replace answers on the prepared form before it's approved; choices must be exact options.
    An answer marked to remember is also saved to the profile's answer bank, and so is the first
    answer to a system field such as interview recording consent. Clearing a cover
    letter Teky drafted adds its file to `cleared_letters`, for the caller to delete once the edit
    is committed (`remove_drafted_letters`)."""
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
    remembered: list[tuple[FormField, str, bool]] = []
    company = ""
    if any(e.remember and e.value is not None for e in edits):
        if profile_path is None:
            raise InvalidAnswer("answers can't be saved for next time here")
        company = await company_name(session, app.id)
    for edit in edits:
        field = fields.get(edit.field_key)
        if field is None:
            raise InvalidAnswer(f"the form has no field {edit.field_key!r}")
        if edit.value is None:
            old = answers.pop(field.key, None)
            if old is not None and cleared_letters is not None and (path := _drafted_letter(old)):
                cleared_letters.append(path)
            unanswered[field.key] = Unanswered(field_key=field.key, reason=CLEARED)
            continue
        value = _check_edit(field, edit.value)
        if edit.remember:
            remembered.append((field, _rememberable(field, value, company), True))
        elif system_field(field) is not None and profile_path and isinstance(value, str):
            # The first answer to a system field is kept without the tick; later ones aren't.
            remembered.append((field, value, False))
        answers[field.key] = Answer(
            field_key=field.key,
            value=value,
            source="human",
            confidence=1.0,
            rationale="set by a person in review",
        )
        unanswered.pop(field.key, None)
    store_sheet(form, list(fields), answers.values(), unanswered.values())
    record_event(
        session,
        EntityType.APPLICATION,
        app.id,
        "answers_edited",
        {"fields": [e.field_key for e in edits], "actor": actor},
    )
    await session.flush()
    if remembered and profile_path:
        # After the edit is flushed, so a failed profile save fails the request and the edit
        # rolls back. The profile is written before the commit, though: should the commit then
        # fail, the answer stays saved for next time with the edit lost, which is harmless.
        await asyncio.to_thread(_remember, profile_path, remembered, company)
    return form
