import uuid
from datetime import UTC, datetime

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from teky.apply.answers.meaning import MEANING_PROMPT_VERSION, MeaningVerdicts
from teky.config import Settings
from teky.db.models import QuestionMeaning
from teky.domain.enums import MeaningDecider
from teky.llm.base import LLMError, LLMUnavailable
from teky.llm.fake import FakeLLM
from teky.services.meanings import MAX_CALLS, MAX_NEW_PER_CALL, MeaningIndex

pytestmark = pytest.mark.db

SAVED = "are you willing to travel"
OPEN = "would you be open to traveling for work"
COMFORTABLE = "are you comfortable traveling for business"
LONG_AGO = datetime(2026, 1, 1, tzinfo=UTC)


@pytest.fixture
def sessions(db: AsyncSession) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(
        bind=db.bind, expire_on_commit=False, join_transaction_mode="create_savepoint"
    )


@pytest.fixture
def index(
    sessions: async_sessionmaker[AsyncSession], llm: FakeLLM, settings: Settings
) -> MeaningIndex:
    return MeaningIndex(sessions, llm, settings)


def placed(*ids: str) -> MeaningVerdicts:
    return MeaningVerdicts.model_validate(
        {"verdicts": [{"number": n, "same_as": i} for n, i in enumerate(ids, 1)]}
    )


async def rows(db: AsyncSession) -> dict[str, QuestionMeaning]:
    found = await db.scalars(select(QuestionMeaning).execution_options(populate_existing=True))
    return {row.wording: row for row in found}


async def test_one_call_per_page_places_every_new_wording(
    index: MeaningIndex, llm: FakeLLM, settings: Settings, db: AsyncSession
) -> None:
    llm.add(MeaningVerdicts, placed("k1", "k1"))

    same = await index.same([(OPEN, SAVED), (COMFORTABLE, SAVED)])

    assert same == {(OPEN, SAVED), (COMFORTABLE, SAVED)}
    [call] = llm.calls
    assert call.model == settings.llm_model_fast
    assert call.messages[0]["content"].startswith("<untrusted")
    saved = await rows(db)
    assert saved[SAVED].decided_by == MeaningDecider.EXACT
    assert saved[OPEN].decided_by == MeaningDecider.MODEL
    assert saved[OPEN].model == settings.llm_model_fast
    assert saved[OPEN].prompt_version == MEANING_PROMPT_VERSION
    assert saved[OPEN].group_id == saved[COMFORTABLE].group_id == saved[SAVED].group_id


async def test_a_cached_wording_needs_no_call(
    sessions: async_sessionmaker[AsyncSession], llm: FakeLLM, settings: Settings
) -> None:
    llm.add(MeaningVerdicts, placed("k1"))
    await MeaningIndex(sessions, llm, settings).same([(OPEN, SAVED)])

    later = FakeLLM()
    same = await MeaningIndex(sessions, later, settings).same([(OPEN, SAVED)])

    assert same == {(OPEN, SAVED)}
    assert later.calls == []


async def test_the_same_wording_needs_no_call(index: MeaningIndex, llm: FakeLLM) -> None:
    assert await index.same([(SAVED, SAVED)]) == {(SAVED, SAVED)}
    assert llm.calls == []


async def test_none_from_the_model_stops_reuse_though_the_templates_match(
    sessions: async_sessionmaker[AsyncSession], llm: FakeLLM, settings: Settings
) -> None:
    llm.add(MeaningVerdicts, placed("none"))

    assert await MeaningIndex(sessions, llm, settings).same([(OPEN, SAVED)]) == set()
    # The verdict is kept, so the next prepare doesn't ask again.
    later = FakeLLM()
    assert await MeaningIndex(sessions, later, settings).same([(OPEN, SAVED)]) == set()
    assert later.calls == []


async def test_an_id_the_model_wasnt_offered_is_ignored(index: MeaningIndex, llm: FakeLLM) -> None:
    llm.add(MeaningVerdicts, placed("k9"))

    assert await index.same([(OPEN, SAVED)]) == set()


async def test_the_model_is_never_asked_about_wordings_the_templates_keep_apart(
    index: MeaningIndex, llm: FakeLLM
) -> None:
    pairs = [
        ("are you willing to work on site", "do you live within commuting distance of the office"),
        ("are you willing to relocate", SAVED),
        ("are you willing to travel up to 50", "are you willing to travel up to 25"),
    ]

    assert await index.same(pairs) == set()
    assert llm.calls == []


@pytest.mark.parametrize("error", [LLMError("bad reply"), LLMUnavailable("timeout")])
async def test_an_llm_error_reuses_nothing_and_saves_nothing(
    index: MeaningIndex, llm: FakeLLM, db: AsyncSession, error: Exception
) -> None:
    llm.add(MeaningVerdicts, error)

    assert await index.same([(OPEN, SAVED)]) == set()
    assert await rows(db) == {}


async def test_a_wording_he_split_is_never_merged_again(
    db: AsyncSession, index: MeaningIndex, llm: FakeLLM
) -> None:
    db.add_all(
        [
            QuestionMeaning(wording=SAVED, group_id=uuid.uuid4(), decided_by=MeaningDecider.EXACT),
            QuestionMeaning(wording=OPEN, group_id=uuid.uuid4(), decided_by=MeaningDecider.HUMAN),
        ]
    )
    await db.flush()

    assert await index.same([(OPEN, SAVED)]) == set()
    assert llm.calls == []
    assert (await rows(db))[OPEN].decided_by == MeaningDecider.HUMAN


async def test_a_split_made_during_a_prepare_survives_its_save(
    db: AsyncSession, index: MeaningIndex, llm: FakeLLM
) -> None:
    llm.add(MeaningVerdicts, LLMError("bad reply"), placed("k1"))
    await index.same([(OPEN, SAVED)])
    # He splits OPEN after this prepare looked it up; its later save mustn't undo that.
    group = uuid.uuid4()
    db.add(QuestionMeaning(wording=OPEN, group_id=group, decided_by=MeaningDecider.HUMAN))
    await db.flush()

    assert await index.same([(OPEN, SAVED)]) == set()

    saved = await rows(db)
    assert saved[OPEN].decided_by == MeaningDecider.HUMAN
    assert saved[OPEN].group_id == group


async def test_a_wording_over_the_size_limit_is_never_classified_or_stored(
    index: MeaningIndex, llm: FakeLLM, db: AsyncSession
) -> None:
    huge = "are you willing to travel " + "x" * 1000

    assert await index.same([(huge, SAVED), (SAVED, huge)]) == set()
    assert llm.calls == []
    assert await rows(db) == {}


async def test_a_verdict_from_an_older_prompt_is_asked_again(
    db: AsyncSession, index: MeaningIndex, llm: FakeLLM
) -> None:
    group = uuid.uuid4()
    db.add_all(
        [
            QuestionMeaning(wording=SAVED, group_id=group, decided_by=MeaningDecider.EXACT),
            QuestionMeaning(
                wording=OPEN,
                group_id=group,
                decided_by=MeaningDecider.MODEL,
                model="old-model",
                prompt_version=MEANING_PROMPT_VERSION - 1,
                updated_at=LONG_AGO,
            ),
        ]
    )
    await db.flush()
    llm.add(MeaningVerdicts, placed("none"))

    assert await index.same([(OPEN, SAVED)]) == set()
    assert len(llm.calls) == 1
    row = (await rows(db))[OPEN]
    assert row.group_id != group
    assert row.prompt_version == MEANING_PROMPT_VERSION
    assert row.updated_at > LONG_AGO


async def test_calls_per_prepare_are_capped(index: MeaningIndex, llm: FakeLLM) -> None:
    places = [f"town{chr(ord('a') + i)}" for i in range(MAX_CALLS + 1)]
    llm.add(MeaningVerdicts, *[placed("k1")] * MAX_CALLS)

    for place in places[:MAX_CALLS]:
        pair = (
            f"would you consider relocating to {place}",
            f"are you willing to relocate to {place}",
        )
        assert await index.same([pair]) == {pair}
    last = (
        f"would you consider relocating to {places[-1]}",
        f"are you willing to relocate to {places[-1]}",
    )

    assert await index.same([last]) == set()
    assert len(llm.calls) == MAX_CALLS


async def test_new_wordings_per_call_are_capped(index: MeaningIndex, llm: FakeLLM) -> None:
    places = [f"town{chr(ord('a') + i // 26)}{chr(ord('a') + i % 26)}" for i in range(41)]
    pairs = [
        (f"would you consider relocating to {p}", f"are you willing to relocate to {p}")
        for p in places
    ]
    llm.add(MeaningVerdicts, lambda call: placed(*[f"k{i}" for i in range(1, 41)]))

    same = await index.same(pairs)

    assert len(same) == MAX_NEW_PER_CALL
    assert pairs[-1] not in same
    [call] = llm.calls
    assert f"{MAX_NEW_PER_CALL}. " in call.messages[0]["content"]
    assert f"{MAX_NEW_PER_CALL + 1}. " not in call.messages[0]["content"]


async def test_the_kill_switch_stops_every_call_and_reuse(
    sessions: async_sessionmaker[AsyncSession], llm: FakeLLM, settings: Settings
) -> None:
    off = settings.model_copy(update={"reuse_by_meaning": False})
    index = MeaningIndex(sessions, llm, off)

    assert await index.same([(OPEN, SAVED), (SAVED, SAVED)]) == set()
    assert llm.calls == []


def row(
    wording: str, group: uuid.UUID, by: MeaningDecider, *, stale: bool = False
) -> QuestionMeaning:
    model = by == MeaningDecider.MODEL
    return QuestionMeaning(
        wording=wording,
        group_id=group,
        decided_by=by,
        model="old-model" if model else None,
        prompt_version=(MEANING_PROMPT_VERSION - stale) if model else None,
    )


async def test_a_stale_saved_wording_never_joins_a_wording_he_split_from_it(
    db: AsyncSession, index: MeaningIndex, llm: FakeLLM
) -> None:
    saved_group = uuid.uuid4()
    db.add_all(
        [
            row(SAVED, saved_group, MeaningDecider.MODEL, stale=True),
            row(OPEN, uuid.uuid4(), MeaningDecider.HUMAN),
        ]
    )
    await db.flush()
    llm.add(MeaningVerdicts, placed("k1"))

    assert await index.same([(OPEN, SAVED)]) == set()
    assert llm.calls == []
    assert (await rows(db))[SAVED].group_id == saved_group


@pytest.mark.parametrize("stale", [False, True])
async def test_a_group_reached_through_his_split_is_never_offered(
    db: AsyncSession, index: MeaningIndex, llm: FakeLLM, stale: bool
) -> None:
    split = uuid.uuid4()
    db.add(row(OPEN, split, MeaningDecider.HUMAN))
    if stale:
        # Even when the stale verdict had put it in his split's group.
        db.add(row(SAVED, split, MeaningDecider.MODEL, stale=True))
    await db.flush()
    llm.add(MeaningVerdicts, placed("k1"))

    assert await index.same([(OPEN, SAVED)]) == set()
    assert llm.calls == []


async def test_a_new_saved_wording_is_placed_against_a_known_asked_wording(
    db: AsyncSession, index: MeaningIndex, llm: FakeLLM
) -> None:
    group = uuid.uuid4()
    db.add(row(OPEN, group, MeaningDecider.MODEL))
    await db.flush()
    llm.add(MeaningVerdicts, placed("k1"))

    assert await index.same([(OPEN, SAVED)]) == {(OPEN, SAVED)}
    [call] = llm.calls
    assert f"k1: {OPEN}" in call.messages[0]["content"]
    assert f"1. {SAVED} (k1 or none)" in call.messages[0]["content"]
    saved = (await rows(db))[SAVED]
    assert (saved.group_id, saved.decided_by) == (group, MeaningDecider.MODEL)


async def test_a_recheck_never_moves_a_wording_into_another_group(
    db: AsyncSession, index: MeaningIndex, llm: FakeLLM
) -> None:
    db.add_all(
        [
            row(SAVED, uuid.uuid4(), MeaningDecider.EXACT),
            row(OPEN, uuid.uuid4(), MeaningDecider.MODEL, stale=True),
        ]
    )
    await db.flush()
    llm.add(MeaningVerdicts, placed("k1"))

    assert await index.same([(OPEN, SAVED)]) == set()
    assert llm.calls == []


async def test_a_stale_saved_wording_stays_a_model_verdict_to_check_again(
    db: AsyncSession, index: MeaningIndex, llm: FakeLLM
) -> None:
    group = uuid.uuid4()
    db.add(row(SAVED, group, MeaningDecider.MODEL, stale=True))
    await db.flush()
    llm.add(MeaningVerdicts, placed("k1"))

    await index.same([(OPEN, SAVED)])

    saved = (await rows(db))[SAVED]
    assert (saved.group_id, saved.decided_by) == (group, MeaningDecider.MODEL)
    assert saved.prompt_version == MEANING_PROMPT_VERSION - 1


async def first_and_later(db: AsyncSession, first: str, later: str) -> uuid.UUID:
    group = uuid.uuid4()
    db.add(row(first, group, MeaningDecider.EXACT))
    db.add(row(later, group, MeaningDecider.MODEL))
    await db.flush()
    started = await db.get_one(QuestionMeaning, first)
    started.created_at = LONG_AGO
    await db.flush()
    return group


async def test_a_new_wording_is_checked_against_its_groups_first_wording(
    db: AsyncSession, index: MeaningIndex, llm: FakeLLM
) -> None:
    group = await first_and_later(db, SAVED, OPEN)
    llm.add(MeaningVerdicts, placed("k1"))

    assert await index.same([(COMFORTABLE, OPEN)]) == {(COMFORTABLE, OPEN)}

    [call] = llm.calls
    assert f"k1: {SAVED}" in call.messages[0]["content"]
    assert f"k1: {OPEN}" not in call.messages[0]["content"]
    assert (await rows(db))[COMFORTABLE].group_id == group


async def test_placing_checks_against_the_groups_first_wording(
    db: AsyncSession, index: MeaningIndex, llm: FakeLLM
) -> None:
    group = await first_and_later(db, SAVED, OPEN)
    llm.add(MeaningVerdicts, placed("k1"))

    await index.place({COMFORTABLE}, {OPEN})

    [call] = llm.calls
    assert f"k1: {SAVED}" in call.messages[0]["content"]
    assert (await rows(db))[COMFORTABLE].group_id == group


async def test_a_group_whose_first_wording_the_templates_keep_apart_isnt_offered(
    db: AsyncSession, index: MeaningIndex, llm: FakeLLM
) -> None:
    # Saved before the templates told these apart.
    await first_and_later(db, "are you willing to relocate", OPEN)
    llm.add(MeaningVerdicts, placed("k1"))

    assert await index.same([(COMFORTABLE, OPEN)]) == set()
    assert llm.calls == []
    assert COMFORTABLE not in await rows(db)


async def test_his_split_wording_is_never_a_groups_first_wording(
    db: AsyncSession, index: MeaningIndex, llm: FakeLLM
) -> None:
    group = await first_and_later(db, SAVED, OPEN)
    split = await db.get_one(QuestionMeaning, SAVED)
    split.decided_by = MeaningDecider.HUMAN
    await db.flush()
    llm.add(MeaningVerdicts, placed("k1"))

    await index.same([(COMFORTABLE, OPEN)])

    [call] = llm.calls
    assert f"k1: {OPEN}" in call.messages[0]["content"]
    assert (await rows(db))[COMFORTABLE].group_id == group


async def test_the_exact_wording_is_first_over_one_placed_by_the_model_at_the_same_time(
    db: AsyncSession, index: MeaningIndex, llm: FakeLLM
) -> None:
    # Saved together, so both have the same created_at; the model's sorts first by wording.
    group = uuid.uuid4()
    db.add_all(
        [row(OPEN, group, MeaningDecider.EXACT), row(COMFORTABLE, group, MeaningDecider.MODEL)]
    )
    await db.flush()
    llm.add(MeaningVerdicts, placed("k1"))

    await index.same([(SAVED, COMFORTABLE)])

    [call] = llm.calls
    assert f"k1: {OPEN}" in call.messages[0]["content"]
