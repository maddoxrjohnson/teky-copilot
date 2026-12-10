import uuid

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from teky.apply.answers.meaning import MEANING_PROMPT_VERSION, MeaningVerdicts
from teky.apply.profile import Profile, load_profile
from teky.config import REPO_ROOT, Settings
from teky.db.models import QuestionMeaning
from teky.domain.enums import MeaningDecider
from teky.llm.fake import FakeLLM
from teky.services.applying.propagate import answer_group
from teky.services.meanings import MeaningIndex
from teky.services.open_questions import NothingToSplit, NotInGroup, open_questions, split_off
from tests.clients import client_with
from tests.services.test_open_questions import (
    LANGUAGE,
    MIN_CONFIDENCE,
    TRAVEL,
    TRAVEL_AGAIN,
    radio,
    text,
    waiting,
)
from tests.services.test_propagate import answer_on, answered, travel_group

pytestmark = pytest.mark.db

AGAIN = "would you be open to traveling for work"
SAVED = "are you willing to travel"


def placed(*ids: str) -> MeaningVerdicts:
    return MeaningVerdicts.model_validate(
        {"verdicts": [{"number": n, "same_as": i} for n, i in enumerate(ids, 1)]}
    )


@pytest.fixture
def profile() -> Profile:
    made_up = load_profile(REPO_ROOT / "profile.example.yaml")
    return made_up.model_copy(update={"answer_bank": [], "ask_each_time": []})


@pytest.fixture
def sessions(db: AsyncSession) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(
        bind=db.bind, expire_on_commit=False, join_transaction_mode="create_savepoint"
    )


async def meaning(db: AsyncSession, wording: str) -> QuestionMeaning | None:
    return await db.scalar(
        select(QuestionMeaning)
        .where(QuestionMeaning.wording == wording)
        .execution_options(populate_existing=True)
    )


async def test_a_split_wording_leaves_its_group_for_one_of_its_own(
    db: AsyncSession, profile: Profile
) -> None:
    source = await waiting(db, radio(TRAVEL))
    other = await waiting(db, radio(TRAVEL_AGAIN), company="Globex")
    await travel_group(db)
    before = await meaning(db, AGAIN)
    assert before is not None
    old_group = before.group_id
    [group] = (await open_questions(db, profile, MIN_CONFIDENCE)).groups

    await split_off(db, group.id, other.id, "#q", profile=profile, min_confidence=MIN_CONFIDENCE)

    after = await meaning(db, AGAIN)
    assert after is not None
    assert after.decided_by == MeaningDecider.HUMAN
    assert after.group_id != old_group
    assert (after.model, after.prompt_version) == (None, None)
    groups = (await open_questions(db, profile, MIN_CONFIDENCE)).groups
    assert sorted([f.application_id for f in g.fields] for g in groups) == sorted(
        [[source.id], [other.id]]
    )


async def test_a_split_that_would_separate_nothing_is_refused(
    db: AsyncSession, profile: Profile
) -> None:
    alone = await waiting(db, radio(TRAVEL_AGAIN))
    acme = await waiting(db, radio(TRAVEL, key="#o"), company="Acme")
    globex = await waiting(db, radio(TRAVEL, key="#o"), company="Globex")
    groups = (await open_questions(db, profile, MIN_CONFIDENCE)).groups
    [lone] = [g for g in groups if g.fields[0].application_id == alone.id]
    [same] = [g for g in groups if g.fields[0].field_key == "#o"]
    assert {f.application_id for f in same.fields} == {acme.id, globex.id}

    with pytest.raises(NothingToSplit):
        await split_off(db, lone.id, alone.id, "#q", profile=profile, min_confidence=MIN_CONFIDENCE)
    with pytest.raises(NothingToSplit):
        await split_off(db, same.id, acme.id, "#o", profile=profile, min_confidence=MIN_CONFIDENCE)

    assert await meaning(db, AGAIN) is None
    assert await meaning(db, SAVED) is None


async def test_without_reuse_by_meaning_there_is_nothing_to_split(
    db: AsyncSession, profile: Profile
) -> None:
    await waiting(db, radio(TRAVEL))
    other = await waiting(db, radio(TRAVEL), company="Globex")
    [group] = (await open_questions(db, profile, MIN_CONFIDENCE, by_meaning=False)).groups

    with pytest.raises(NothingToSplit):
        await split_off(
            db,
            group.id,
            other.id,
            "#q",
            profile=profile,
            min_confidence=MIN_CONFIDENCE,
            by_meaning=False,
        )


async def test_a_split_takes_the_others_asking_the_same_wording_along(
    db: AsyncSession, profile: Profile
) -> None:
    acme = await waiting(db, radio(TRAVEL_AGAIN))
    globex = await waiting(db, radio(TRAVEL_AGAIN), company="Globex")
    initech = await waiting(db, radio(TRAVEL), company="Initech")
    await travel_group(db)
    [group] = (await open_questions(db, profile, MIN_CONFIDENCE)).groups
    assert {f.wording for f in group.fields} == {AGAIN, "are you willing to travel"}

    await split_off(db, group.id, acme.id, "#q", profile=profile, min_confidence=MIN_CONFIDENCE)

    groups = (await open_questions(db, profile, MIN_CONFIDENCE)).groups
    assert sorted(sorted(str(f.application_id) for f in g.fields) for g in groups) == sorted(
        [sorted([str(acme.id), str(globex.id)]), [str(initech.id)]]
    )


async def test_the_model_never_puts_a_split_wording_back(
    db: AsyncSession,
    profile: Profile,
    sessions: async_sessionmaker[AsyncSession],
    llm: FakeLLM,
    settings: Settings,
) -> None:
    await waiting(db, radio(TRAVEL))
    other = await waiting(db, radio(TRAVEL_AGAIN), company="Globex")
    await travel_group(db)
    [group] = (await open_questions(db, profile, MIN_CONFIDENCE)).groups
    await split_off(db, group.id, other.id, "#q", profile=profile, min_confidence=MIN_CONFIDENCE)
    # Its old partner's verdict goes stale, so the model would be asked about the pair again
    # and says they match: only his split keeps them apart.
    partner = await meaning(db, SAVED)
    assert partner is not None
    partner.decided_by = MeaningDecider.MODEL
    partner.prompt_version = MEANING_PROMPT_VERSION - 1
    await db.flush()
    llm.add(MeaningVerdicts, placed("k1"))

    assert await MeaningIndex(sessions, llm, settings).same([(AGAIN, SAVED)]) == set()
    assert llm.calls == []
    row = await meaning(db, AGAIN)
    assert row is not None
    assert row.decided_by == MeaningDecider.HUMAN


async def test_a_copied_answer_stays_but_no_longer_follows_the_group(
    db: AsyncSession, profile: Profile
) -> None:
    source = await waiting(db, radio(TRAVEL))
    other = await waiting(db, radio(TRAVEL_AGAIN), company="Globex")
    third = await waiting(db, radio(TRAVEL), company="Initech")
    await travel_group(db)
    await answered(db, source, "#q", "Yes")
    groups = (await open_questions(db, profile, MIN_CONFIDENCE)).groups
    [group] = [g for g in groups if any(f.application_id == other.id for f in g.fields)]

    await split_off(db, group.id, other.id, "#q", profile=profile, min_confidence=MIN_CONFIDENCE)
    [travel] = [
        g
        for g in (await open_questions(db, profile, MIN_CONFIDENCE)).groups
        if any(f.application_id == third.id for f in g.fields)
    ]
    result = await answer_group(db, travel.id, "No", profile, MIN_CONFIDENCE)

    assert other.id not in {f.application_id for f in result.filled}
    kept = await answer_on(db, other)
    assert kept is not None
    assert kept.value == "Yes"
    changed = await answer_on(db, third)
    assert changed is not None
    assert changed.value == "No"


async def test_an_unknown_group_or_member_is_refused(db: AsyncSession, profile: Profile) -> None:
    app = await waiting(db, radio(TRAVEL), text(LANGUAGE, key="#lang"))
    groups = (await open_questions(db, profile, MIN_CONFIDENCE)).groups
    [travel] = [g for g in groups if g.fields[0].field_key == "#q"]

    with pytest.raises(NotInGroup):
        await split_off(
            db, "nosuchgroup", app.id, "#q", profile=profile, min_confidence=MIN_CONFIDENCE
        )
    with pytest.raises(NotInGroup):
        await split_off(
            db, travel.id, app.id, "#lang", profile=profile, min_confidence=MIN_CONFIDENCE
        )
    with pytest.raises(NotInGroup):
        await split_off(
            db, travel.id, uuid.uuid4(), "#q", profile=profile, min_confidence=MIN_CONFIDENCE
        )


async def test_the_split_route_splits_without_asking_the_model(
    client: httpx.AsyncClient, db: AsyncSession, llm: FakeLLM
) -> None:
    await waiting(db, radio(TRAVEL))
    other = await waiting(db, radio(TRAVEL_AGAIN), company="Globex")
    await travel_group(db)
    [group] = (await client.get("/api/questions/open")).json()["groups"]

    resp = await client.post(
        f"/api/questions/{group['id']}/split",
        json={"application_id": str(other.id), "field_key": "#q"},
    )

    assert resp.status_code == 204
    assert len((await client.get("/api/questions/open")).json()["groups"]) == 2
    assert llm.calls == []


async def test_the_split_route_refuses_an_unknown_member(
    client: httpx.AsyncClient, db: AsyncSession
) -> None:
    app = await waiting(db, radio(TRAVEL))
    [group] = (await client.get("/api/questions/open")).json()["groups"]

    resp = await client.post(
        f"/api/questions/{group['id']}/split",
        json={"application_id": str(app.id), "field_key": "#other"},
    )
    missing = await client.post(
        "/api/questions/nosuchgroup/split",
        json={"application_id": str(app.id), "field_key": "#q"},
    )

    assert (resp.status_code, missing.status_code) == (404, 404)


async def test_the_split_route_refuses_a_split_that_separates_nothing(
    client: httpx.AsyncClient, db: AsyncSession
) -> None:
    app = await waiting(db, radio(TRAVEL))
    [group] = (await client.get("/api/questions/open")).json()["groups"]

    resp = await client.post(
        f"/api/questions/{group['id']}/split",
        json={"application_id": str(app.id), "field_key": "#q"},
    )

    assert resp.status_code == 409


async def test_the_demo_cant_split(settings: Settings) -> None:
    async with client_with(settings.model_copy(update={"demo": True})) as client:
        resp = await client.post(
            "/api/questions/somegroup/split",
            json={"application_id": str(uuid.uuid4()), "field_key": "#q"},
        )

    assert resp.status_code == 409
