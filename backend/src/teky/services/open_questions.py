"""The questions still open on every form waiting for him, with the reworded ones that mean the
same gathered together, so one answer can serve them all. Grouping reads only the verdicts
already in question_meanings; new wordings are placed at the end of a prepare."""

import asyncio
import hashlib
import uuid
from collections.abc import Collection, Iterable
from dataclasses import dataclass

import structlog
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from teky.apply.answers.meaning import MEANING_PROMPT_VERSION, fit_key, reuse_barred
from teky.apply.answers.questionnaire import asked_wordings
from teky.apply.form import FieldKind, FormField
from teky.apply.profile import Profile, Schema, load_profile
from teky.apply.sheet import Answer, AnswerSheet, FileRef, Source, is_placeholder
from teky.config import Settings
from teky.db.models import Application, Company, Job, PreparedForm, QuestionMeaning
from teky.domain.enums import MeaningDecider
from teky.services.applying.prepared_forms import CLEARED, form_fields, form_sheet
from teky.services.applying.types import EDITABLE
from teky.services.meanings import MeaningIndex

log = structlog.get_logger()

NO_FAMILY = "it isn't one of the questions whose answer may fill another wording"
# Placing runs after the prepare is committed, so it may hold up the job only this long.
PLACE_TIMEOUT_S = 20

type _Fit = tuple[str, str, tuple[str, ...]]


class OpenField(Schema):
    application_id: uuid.UUID
    company: str
    job_title: str
    field_key: str
    label: str
    answer: str | list[str] | None
    source: Source | None
    # As asked_wordings normalises it: a split moves every field asking the same one.
    wording: str


class BarredField(OpenField):
    reason: str


class OpenGroup(Schema):
    # Stable while the group's wordings and options stay the same.
    id: str
    label: str
    kind: FieldKind
    options: list[str]
    fields: list[OpenField]


class OpenQuestions(Schema):
    groups: list[OpenGroup]
    barred: list[BarredField]


@dataclass(frozen=True, slots=True)
class OpenEntry:
    item: OpenField
    field: FormField
    wording: str
    fit: _Fit | None
    barred: str | None


def _is_open(answer: Answer | None, unanswered: str | None, min_confidence: float) -> bool:
    if answer is None:
        # One he emptied himself he means to leave empty.
        return unanswered is not None and unanswered != CLEARED
    # A reused or copied answer stays open to his own, even where it came from him.
    if answer.reused is not None:
        return True
    return answer.source != "human" and answer.confidence < min_confidence


type FormRow = tuple[uuid.UUID, str, str, list[FormField], AnswerSheet]


async def waiting_forms(
    session: AsyncSession, only: Collection[uuid.UUID] | None = None
) -> list[FormRow]:
    """The prepared forms of applications still waiting for him, read afresh."""
    query = (
        select(Application.id, Company.name, Job.title, PreparedForm)
        .join(Job, Job.id == Application.job_id)
        .join(Company, Company.id == Job.company_id)
        .join(PreparedForm, PreparedForm.application_id == Application.id)
        .where(Application.status.in_(EDITABLE))
        .order_by(PreparedForm.prepared_at, Application.id)
        .execution_options(populate_existing=True)
    )
    if only is not None:
        query = query.where(Application.id.in_(only))
    return [
        (app_id, company, title, form_fields(form), form_sheet(form))
        for app_id, company, title, form in await session.execute(query)
    ]


def entry(
    app_id: uuid.UUID,
    company: str,
    title: str,
    field: FormField,
    answer: Answer | None,
    *,
    profile: Profile,
) -> OpenEntry:
    value = None if answer is None or isinstance(answer.value, FileRef) else answer.value
    wording = asked_wordings(field.label, company)[0]
    item = OpenField(
        application_id=app_id,
        company=company,
        job_title=title,
        field_key=field.key,
        label=field.label,
        answer=value,
        source=None if answer is None else answer.source,
        wording=wording,
    )
    # As reuse_allowed decides, with the cheap template check first.
    fit = fit_key(field.label)
    barred = NO_FAMILY if fit is None else reuse_barred(field, company, profile)
    return OpenEntry(item, field, wording, fit, barred)


def open_fields(rows: list[FormRow], profile: Profile, min_confidence: float) -> list[OpenEntry]:
    found = []
    for app_id, company, title, fields, sheet in rows:
        unanswered = {u.field_key: u.reason for u in sheet.unanswered}
        for field in fields:
            answer = sheet.answer_for(field.key)
            if _is_open(answer, unanswered.get(field.key), min_confidence):
                found.append(entry(app_id, company, title, field, answer, profile=profile))
    return found


def option_key(option: str) -> str:
    # Only case and spacing: name_key drops "+" and "#", which tell C, C++ and C# apart.
    return " ".join(option.casefold().split())


def _options_key(field: FormField) -> tuple[str, ...]:
    if not field.is_choice:
        return ()
    return tuple(sorted({option_key(o) for o in field.options if not is_placeholder(o)}))


def _group_id(meaning: uuid.UUID | None, one: OpenEntry) -> str:
    # The template fit is part of the key, so a verdict cached before the templates changed
    # can't keep two wordings together that they now tell apart.
    base = f"group:{meaning}" if meaning is not None else f"wording:{one.wording}"
    picks = "several" if one.field.kind == "checkbox" else "one"
    parts = [
        base,
        repr(one.fit),
        picks if one.field.is_choice else "text",
        *_options_key(one.field),
    ]
    return hashlib.sha256("\n".join(parts).encode()).hexdigest()[:24]


async def _cached_groups(session: AsyncSession, wordings: set[str]) -> dict[str, uuid.UUID]:
    if not wordings:
        return {}
    rows = await session.execute(
        select(QuestionMeaning).where(QuestionMeaning.wording.in_(wordings))
    )
    # A model verdict from an older prompt counts as unknown, as MeaningIndex treats it.
    return {
        row.wording: row.group_id
        for row in rows.scalars()
        if not (
            row.decided_by == MeaningDecider.MODEL
            and (row.prompt_version or 0) < MEANING_PROMPT_VERSION
        )
    }


async def grouped(
    session: AsyncSession, entries: Iterable[OpenEntry], *, by_meaning: bool = True
) -> dict[str, list[OpenEntry]]:
    """Those an answer may be copied between, by group id: their meaning and options. Without
    by_meaning (its switch off), only the same wording groups."""
    allowed = [o for o in entries if o.barred is None]
    words = {o.wording for o in allowed}
    meanings = await _cached_groups(session, words) if by_meaning else {}
    groups: dict[str, list[OpenEntry]] = {}
    for one in allowed:
        groups.setdefault(_group_id(meanings.get(one.wording), one), []).append(one)
    return groups


async def open_questions(
    session: AsyncSession, profile: Profile, min_confidence: float, *, by_meaning: bool = True
) -> OpenQuestions:
    """Every open field on the forms waiting for him: the ones an answer may be copied between,
    grouped by meaning and options, and the rest one per form with why not. Asks no model."""
    rows = await waiting_forms(session)
    found = await asyncio.to_thread(open_fields, rows, profile, min_confidence)
    return OpenQuestions(
        groups=[
            OpenGroup(
                id=key,
                label=members[0].field.label,
                kind=members[0].field.kind,
                options=[o for o in members[0].field.options if not is_placeholder(o)]
                if members[0].field.is_choice
                else [],
                fields=[o.item for o in members],
            )
            for key, members in (await grouped(session, found, by_meaning=by_meaning)).items()
        ],
        barred=[
            BarredField(**o.item.model_dump(), reason=o.barred)
            for o in found
            if o.barred is not None
        ],
    )


class NotInGroup(Exception):
    def __init__(self, group: str) -> None:
        super().__init__(f"no such open question in group {group!r}")


class NothingToSplit(Exception):
    def __init__(self) -> None:
        super().__init__("every other application in the group asks it in the same words")


async def split_off(
    session: AsyncSession,
    group: str,
    application_id: uuid.UUID,
    field_key: str,
    *,
    profile: Profile,
    min_confidence: float,
    by_meaning: bool = True,
) -> None:
    """His "not the same question": the member's wording gets a group of its own, which no model
    verdict may change. Every form asking that exact wording leaves with it. An answer already
    copied onto it stays, but later answers to the old group no longer reach it."""
    rows = await waiting_forms(session)
    found = await asyncio.to_thread(open_fields, rows, profile, min_confidence)
    members = (await grouped(session, found, by_meaning=by_meaning)).get(group, [])
    member = next(
        (
            o
            for o in members
            if o.item.application_id == application_id and o.item.field_key == field_key
        ),
        None,
    )
    if member is None:
        raise NotInGroup(group)
    # Pinning a wording that leaves nothing behind would change nothing now, yet keep the
    # model from ever grouping it again.
    if all(o.wording == member.wording for o in members):
        raise NothingToSplit
    stmt = insert(QuestionMeaning).values(
        wording=member.wording,
        group_id=uuid.uuid4(),
        decided_by=MeaningDecider.HUMAN,
        model=None,
        prompt_version=None,
    )
    await session.execute(
        stmt.on_conflict_do_update(
            index_elements=[QuestionMeaning.wording],
            set_={
                "group_id": stmt.excluded.group_id,
                "decided_by": stmt.excluded.decided_by,
                "model": None,
                "prompt_version": None,
                # A core upsert skips the column's onupdate.
                "updated_at": func.now(),
            },
        )
    )


async def place_open_wordings(
    sessions: async_sessionmaker[AsyncSession],
    application_id: uuid.UUID,
    meanings: MeaningIndex,
    settings: Settings,
) -> None:
    """At the end of a prepare: give this form's open wordings that have no group yet one, so
    the open-questions list shows them with the others they mean the same as. Never fails the
    prepare."""
    try:
        async with asyncio.timeout(PLACE_TIMEOUT_S):
            await _place(sessions, application_id, meanings, settings)
    except Exception:
        log.warning("open_questions.not_placed", application_id=str(application_id), exc_info=True)


async def _place(
    sessions: async_sessionmaker[AsyncSession],
    application_id: uuid.UUID,
    meanings: MeaningIndex,
    settings: Settings,
) -> None:
    profile = await asyncio.to_thread(load_profile, settings.profile_path)
    async with sessions() as session:
        mine = await waiting_forms(session, [application_id])
        here = await asyncio.to_thread(open_fields, mine, profile, settings.apply_min_confidence)
        new = {o.wording for o in here if o.barred is None}
        new -= set(await _cached_groups(session, new))
        if not new:
            return
        rows = await waiting_forms(session)
    found = await asyncio.to_thread(open_fields, rows, profile, settings.apply_min_confidence)
    await meanings.place(
        new,
        {o.wording for o in found if o.barred is None and o.item.application_id != application_id},
    )
