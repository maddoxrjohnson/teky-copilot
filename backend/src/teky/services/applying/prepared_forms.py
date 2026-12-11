import asyncio
import uuid
from collections.abc import Iterable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import structlog
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from teky.apply.answers.meaning import remember_barred
from teky.apply.answers.questionnaire import names_company
from teky.apply.answers.remember import remember, remember_field
from teky.apply.answers.system_fields import system_field
from teky.apply.entries import (
    School,
    StartPart,
    school_name_entry,
    school_start_part,
    schools,
    start_on_record,
)
from teky.apply.form import FormField
from teky.apply.profile import Profile, ProfileError, Schema, load_profile
from teky.apply.sheet import (
    Answer,
    AnswerSheet,
    FileRef,
    Unanswered,
    name_key,
)
from teky.db.models import (
    Application,
    Company,
    Job,
    PreparedForm,
)
from teky.domain.enums import EntityType
from teky.resume.models import MasterResume, MasterResumeError, read_master
from teky.services.applying.types import (
    EDITABLE,
    AnswerEdit,
    AnswersLocked,
    Blocker,
    InvalidAnswer,
    NotRememberable,
    StartSave,
)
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


def _profile_for_remember(path: Path) -> Profile:
    try:
        return load_profile(path)
    except ProfileError as exc:
        raise InvalidAnswer(f"answers can't be saved for next time: {exc}") from exc


def _rememberable(
    field: FormField, value: str | list[str], company: str, profile: Profile | None
) -> str:
    if profile is None:
        raise NotRememberable("answers can't be saved for next time here")
    if (why := remember_barred(field, company, profile)) is not None:
        raise NotRememberable(f"{field.label}: can't be saved for next time, as {why}")
    picked = [value] if isinstance(value, str) else value
    if len(picked) != 1 or not picked[0].strip():
        raise NotRememberable(f"{field.label}: only a single answer can be saved for next time")
    if names_company(picked[0], company):
        raise NotRememberable(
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


def _start_missing(number: int, master: MasterResume, known: list[School]) -> bool:
    # Never over a start already on record, printed, forms-only or in the profile.
    return 1 <= number <= len(known) and (
        known[number - 1].start is None and master.education[number - 1].form_start is None
    )


def _start_boxes(fields: Iterable[FormField]) -> dict[int, dict[StartPart, str]]:
    boxes: dict[int, dict[StartPart, str]] = {}
    for field in fields:
        if (part := school_start_part(field)) is not None:
            boxes.setdefault(part[0], {})[part[1]] = field.key
    return boxes


def _whole(boxes: dict[StartPart, str]) -> bool:
    # A year alone, like "First Year Attended", can never make the month and year a start needs.
    return "date" in boxes or {"month", "year"} <= boxes.keys()


def _names_school(
    number: int, fields: Iterable[FormField], answers: dict[str, Answer], known: list[School]
) -> bool:
    """Whether this form's school box for the entry names the school his records have there: the
    resume may have changed since the form was prepared, and a start must not go to another."""
    if not 1 <= number <= len(known):
        return False
    school = known[number - 1]
    names = {name_key(n) for n in (school.name, *school.other_names)}
    for field in fields:
        answer = answers.get(field.key)
        if school_name_entry(field) == number and answer and isinstance(answer.value, str):
            return name_key(answer.value) in names
    return False


def savable_starts(
    fields: Sequence[FormField], answers: Sequence[Answer], profile_path: Path, resume_path: Path
) -> set[str]:
    """Keys of the fields asking a school's start that his records don't have, which review may
    offer to save there."""
    boxes = _start_boxes(fields)
    if not boxes:
        return set()
    try:
        master = read_master(resume_path)
        known = schools(load_profile(profile_path), master)
    except (MasterResumeError, ProfileError):
        return set()
    given = {a.field_key: a for a in answers}
    return {
        key
        for number, parts in boxes.items()
        if _whole(parts)
        and _start_missing(number, master, known)
        and _names_school(number, fields, given, known)
        for key in parts.values()
    }


def _typed_start(boxes: dict[StartPart, str], answers: dict[str, Answer]) -> dict[StartPart, str]:
    typed: dict[StartPart, str] = {}
    for part, key in boxes.items():
        answer = answers.get(key)
        # Only what he typed: a start nobody has on record can't come from anywhere else.
        if answer and answer.source == "human":
            typed[part] = answer.value if isinstance(answer.value, str) else ""
    return typed


def _save_starts(
    paths: tuple[Path, Path],
    fields: list[FormField],
    answers: dict[str, Answer],
    numbers: set[int],
    ticked_now: set[int],
) -> list[StartSave]:
    resume_path, profile_path = paths
    with locked(resume_path):
        try:
            master = read_master(resume_path)
            known = schools(load_profile(profile_path), master)
        except (MasterResumeError, ProfileError) as exc:
            raise InvalidAnswer(f"the start date can't be saved to your records: {exc}") from exc
        all_boxes = _start_boxes(fields)
        education = list(master.education)
        done: list[StartSave] = []
        for number in sorted(numbers):
            boxes = all_boxes.get(number, {})
            ours = _names_school(number, fields, answers, known)
            if number in ticked_now and not (_whole(boxes) and ours):
                raise InvalidAnswer(
                    f"school {number}'s start can't be saved to your records: the form doesn't"
                    " name that school there, or asks only part of its start"
                )
            typed = _typed_start(boxes, answers)
            start = start_on_record(typed)
            fits = ours and _whole(boxes) and _start_missing(number, master, known)
            if fits and start is not None:
                education[number - 1] = education[number - 1].model_copy(
                    update={"form_start": start}
                )
            missing = next((p for p in ("month", "year") if p not in typed), None)
            waiting = missing if fits and start is None and "date" not in boxes else None
            done += [
                StartSave(field_key=key, saved=fits and start is not None, waiting_on=waiting)
                for key in boxes.values()
                if (a := answers.get(key)) and a.to_records and a.source == "human"
            ]
        if education != master.education:
            write_yaml(resume_path, master.model_copy(update={"education": education}))
        return done


def _school_starting(field: FormField) -> int:
    if (part := school_start_part(field)) is None:
        raise InvalidAnswer(f"{field.label}: only a school's start date is saved to records")
    return part[0]


async def _save_answered_starts(
    edits: Sequence[AnswerEdit],
    fields: dict[str, FormField],
    answers: dict[str, Answer],
    paths: tuple[Path | None, Path | None],
    done: list[StartSave] | None,
) -> None:
    """Saves each school start he ticked once both its halves are typed, whichever was ticked:
    the tick stays with the stored answer, so typing the other half later completes it."""
    boxes = _start_boxes(fields.values())
    touched = {
        part[0]
        for e in edits
        if e.value is not None and (part := school_start_part(fields[e.field_key]))
    }
    ticked = {
        number
        for number in touched
        if any((a := answers.get(k)) and a.to_records for k in boxes.get(number, {}).values())
    }
    if not ticked:
        return
    resume_path, profile_path = paths
    if resume_path is None or profile_path is None:
        raise InvalidAnswer("answers can't be saved to your records here")
    ticked_now = {_school_starting(fields[e.field_key]) for e in edits if e.save_to_records}
    saved = await asyncio.to_thread(
        _save_starts,
        (resume_path, profile_path),
        list(fields.values()),
        answers,
        ticked,
        ticked_now,
    )
    if done is not None:
        done.extend(saved)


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
    resume_path: Path | None = None,
    cleared_letters: list[Path] | None = None,
    saved_starts: list[StartSave] | None = None,
) -> PreparedForm:
    """Replace answers on the prepared form before it's approved; choices must be exact options.
    An answer marked to remember is also saved to the profile's answer bank, and so is the first
    answer to a system field such as interview recording consent. A school's start marked to
    save goes into the master resume as its forms-only start, once its month and year are both
    answered on this form; what became of each goes in `saved_starts`. Clearing a cover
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
    profile: Profile | None = None
    if any(e.remember and e.value is not None for e in edits):
        if profile_path is None:
            raise InvalidAnswer("answers can't be saved for next time here")
        company = await company_name(session, app.id)
        profile = await asyncio.to_thread(_profile_for_remember, profile_path)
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
        if edit.save_to_records:
            _school_starting(field)
        if edit.remember:
            remembered.append((field, _rememberable(field, value, company, profile), True))
        elif system_field(field) is not None and profile_path and isinstance(value, str):
            # The first answer to a system field is kept without the tick; later ones aren't.
            remembered.append((field, value, False))
        answers[field.key] = Answer(
            field_key=field.key,
            value=value,
            source="human",
            confidence=1.0,
            rationale="set by a person in review",
            to_records=edit.save_to_records,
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
    await _save_answered_starts(edits, fields, answers, (resume_path, profile_path), saved_starts)
    return form
