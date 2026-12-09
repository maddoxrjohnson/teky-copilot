import uuid
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from teky.apply.answers.meaning import MEANING_PROMPT_VERSION, MeaningVerdicts
from teky.apply.form import FormField
from teky.apply.profile import Profile, load_profile
from teky.apply.sheet import Answer, Reused, Unanswered
from teky.config import REPO_ROOT, Settings
from teky.db.models import Application, PreparedForm, QuestionMeaning
from teky.domain.applications import ApplicationStatus
from teky.domain.enums import MeaningDecider
from teky.llm.base import LLMError
from teky.llm.fake import FakeLLM
from teky.services.applying.prepared_forms import CLEARED
from teky.services.meanings import MeaningIndex
from teky.services.open_questions import NO_FAMILY, OpenQuestions, open_questions
from teky.storage.yaml_files import write_yaml
from tests.clients import client_with
from tests.factories import make_application, make_job
from tests.services.form_fakes import Harness

pytestmark = pytest.mark.db

YES_NO = ["Yes", "No"]
TRAVEL = "Are you willing to travel?"
TRAVEL_AGAIN = "Would you be open to traveling for work?"
LANGUAGE = "Which programming language do you prefer?"
LANGUAGE_AGAIN = "What is your preferred programming language?"
LANGUAGE_STRONGEST = "What is your strongest programming language?"
MIN_CONFIDENCE = 0.75


@pytest.fixture
def profile() -> Profile:
    made_up = load_profile(REPO_ROOT / "profile.example.yaml")
    return made_up.model_copy(update={"answer_bank": [], "ask_each_time": []})


@pytest.fixture
def sessions(db: AsyncSession) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(
        bind=db.bind, expire_on_commit=False, join_transaction_mode="create_savepoint"
    )


def radio(label: str, key: str = "#q", options: list[str] = YES_NO) -> FormField:
    return FormField(key=key, label=label, kind="radio", options=options)


def text(label: str, key: str = "#q") -> FormField:
    return FormField(key=key, label=label, kind="text")


def answer(key: str, value: str, source: str = "llm", confidence: float = 0.5) -> Answer:
    return Answer.model_validate(
        {"field_key": key, "value": value, "source": source, "confidence": confidence}
    )


async def waiting(
    db: AsyncSession,
    *fields: FormField,
    answers: list[Answer] | None = None,
    status: ApplicationStatus = ApplicationStatus.PENDING_REVIEW,
    company: str = "Acme",
    reason: str = "no rule or saved answer fits",
) -> Application:
    job = await make_job(db, "Backend Engineer", company=company)
    app = await make_application(db, job, status)
    answered = {a.field_key for a in answers or []}
    db.add(
        PreparedForm(
            application_id=app.id,
            resume_version_id=app.resume_version_id,
            adapter="greenhouse",
            form_url="https://boards.greenhouse.io/acme/jobs/1",
            fields=[f.model_dump(mode="json") for f in fields],
            answers=[a.model_dump(mode="json") for a in answers or []],
            unanswered=[
                Unanswered(field_key=f.key, reason=reason).model_dump()
                for f in fields
                if f.key not in answered
            ],
            blockers=[],
            fill_report=[],
            prepared_at=datetime.now(UTC),
        )
    )
    await db.flush()
    return app


async def cache(
    db: AsyncSession,
    group: uuid.UUID,
    *wordings: str,
    decider: MeaningDecider = MeaningDecider.EXACT,
    prompt_version: int | None = None,
) -> None:
    db.add_all(
        QuestionMeaning(
            wording=w, group_id=group, decided_by=decider, prompt_version=prompt_version
        )
        for w in wordings
    )
    await db.flush()


async def listed(db: AsyncSession, profile: Profile) -> OpenQuestions:
    return await open_questions(db, profile, MIN_CONFIDENCE)


def apps_in(found: OpenQuestions) -> list[list[uuid.UUID]]:
    return [[f.application_id for f in g.fields] for g in found.groups]


async def test_reworded_fields_sharing_a_cached_group_come_back_as_one(
    db: AsyncSession, profile: Profile
) -> None:
    first = await waiting(db, radio(TRAVEL))
    second = await waiting(db, radio(TRAVEL_AGAIN), company="Globex")
    await cache(
        db, uuid.uuid4(), "are you willing to travel", "would you be open to traveling for work"
    )

    found = await listed(db, profile)

    [group] = found.groups
    assert [f.application_id for f in group.fields] == [first.id, second.id]
    assert group.label == TRAVEL
    assert group.kind == "radio"
    assert group.options == YES_NO
    assert [f.company for f in group.fields] == ["Acme", "Globex"]
    assert [f.job_title for f in group.fields] == ["Backend Engineer"] * 2
    assert [f.label for f in group.fields] == [TRAVEL, TRAVEL_AGAIN]
    assert found.barred == []


async def test_the_same_group_with_different_options_is_two_groups(
    db: AsyncSession, profile: Profile
) -> None:
    first = await waiting(db, radio(TRAVEL))
    second = await waiting(db, radio(TRAVEL_AGAIN, options=["Yes", "No", "Sometimes"]))
    third = await waiting(db, radio(TRAVEL_AGAIN, options=["no", "YES"]))
    await cache(
        db, uuid.uuid4(), "are you willing to travel", "would you be open to traveling for work"
    )

    found = await listed(db, profile)

    assert apps_in(found) == [[first.id, third.id], [second.id]]
    assert len({g.id for g in found.groups}) == 2


async def test_a_stale_model_verdict_doesnt_group(db: AsyncSession, profile: Profile) -> None:
    first = await waiting(db, radio(TRAVEL))
    second = await waiting(db, radio(TRAVEL_AGAIN))
    await cache(
        db,
        uuid.uuid4(),
        "are you willing to travel",
        "would you be open to traveling for work",
        decider=MeaningDecider.MODEL,
        prompt_version=MEANING_PROMPT_VERSION - 1,
    )

    assert apps_in(await listed(db, profile)) == [[first.id], [second.id]]


async def test_a_cached_group_never_holds_wordings_the_templates_now_keep_apart(
    db: AsyncSession, profile: Profile
) -> None:
    first = await waiting(db, radio(TRAVEL))
    second = await waiting(db, radio("Are you willing to relocate?"))
    await cache(db, uuid.uuid4(), "are you willing to travel", "are you willing to relocate")

    assert apps_in(await listed(db, profile)) == [[first.id], [second.id]]


async def test_one_choice_and_several_choices_are_two_groups(
    db: AsyncSession, profile: Profile
) -> None:
    first = await waiting(db, radio(TRAVEL))
    second = await waiting(db, FormField(key="#q", label=TRAVEL, kind="checkbox", options=YES_NO))

    assert apps_in(await listed(db, profile)) == [[first.id], [second.id]]


async def test_a_field_he_cleared_himself_is_not_open(db: AsyncSession, profile: Profile) -> None:
    await waiting(db, radio(TRAVEL), reason=CLEARED)

    assert await listed(db, profile) == OpenQuestions(groups=[], barred=[])


async def test_an_uncached_wording_is_grouped_by_its_exact_wording(
    db: AsyncSession, profile: Profile
) -> None:
    first = await waiting(db, text(LANGUAGE))
    second = await waiting(db, text(LANGUAGE.upper()))
    third = await waiting(db, text(LANGUAGE_AGAIN))

    found = await listed(db, profile)

    assert apps_in(found) == [[first.id, second.id], [third.id]]
    assert (await listed(db, profile)).groups[0].id == found.groups[0].id


async def test_only_open_answers_on_editable_forms_are_listed(
    db: AsyncSession, profile: Profile
) -> None:
    unanswered = await waiting(db, radio(TRAVEL))
    low = await waiting(db, radio(TRAVEL), answers=[answer("#q", "Yes", confidence=0.5)])
    reused = answer("#q", "Yes", source="answer_bank", confidence=0.8).model_copy(
        update={"reused": Reused(wording="are you willing to travel", how="meaning")}
    )
    copied = await waiting(db, radio(TRAVEL), answers=[reused])
    await waiting(db, radio(TRAVEL), answers=[answer("#q", "Yes", confidence=0.9)])
    await waiting(db, radio(TRAVEL), answers=[answer("#q", "No", "human", 1.0)])
    await waiting(db, radio(TRAVEL), status=ApplicationStatus.APPROVED)
    held = await waiting(db, radio(TRAVEL), status=ApplicationStatus.NEEDS_HUMAN)

    found = await listed(db, profile)

    [group] = found.groups
    assert [f.application_id for f in group.fields] == [
        unanswered.id,
        low.id,
        copied.id,
        held.id,
    ]
    assert [f.answer for f in group.fields] == [None, "Yes", "Yes", None]
    assert [f.source for f in group.fields] == [None, "llm", "answer_bank", None]


async def test_barred_fields_are_listed_once_per_application_with_their_reason(
    db: AsyncSession, profile: Profile
) -> None:
    fields = [
        FormField(
            key="#terms",
            label="I agree to the privacy policy",
            kind="checkbox",
            options=["I agree"],
        ),
        radio("Have you worked at Northwind before?", key="#before"),
        text("Tell us about a project you are proud of.", key="#proud"),
        radio("Are you willing to work on site at Northwind?", key="#onsite"),
    ]
    first = await waiting(db, *fields, company="Northwind Traders")
    second = await waiting(db, *fields, company="Northwind Traders")

    found = await listed(db, profile)

    assert found.groups == []
    assert [(b.application_id, b.field_key) for b in found.barred] == [
        (app, key)
        for app in (first.id, second.id)
        for key in ("#terms", "#before", "#proud", "#onsite")
    ]
    assert [b.reason for b in found.barred[:4]] == [NO_FAMILY] * 3 + [
        "it asks about this company, so the answer wouldn't fit another"
    ]


@pytest.fixture
def api_settings(settings: Settings, tmp_path: Path, profile: Profile) -> Settings:
    path = tmp_path / "profile.yaml"
    write_yaml(path, profile)
    return settings.model_copy(update={"profile_path": path, "demo": False})


async def test_the_route_lists_them_without_asking_the_model(
    client: httpx.AsyncClient, db: AsyncSession, llm: FakeLLM
) -> None:
    app = await waiting(db, radio(TRAVEL), radio(TRAVEL_AGAIN, key="#again"))

    resp = await client.get("/api/questions/open")

    assert resp.status_code == 200
    body = resp.json()
    assert [[f["field_key"] for f in g["fields"]] for g in body["groups"]] == [["#q"], ["#again"]]
    assert body["groups"][0]["fields"][0]["application_id"] == str(app.id)
    assert body["barred"] == []
    assert llm.calls == []


async def test_without_a_profile_the_route_lists_nothing(
    client: httpx.AsyncClient, db: AsyncSession, api_settings: Settings
) -> None:
    await waiting(db, radio(TRAVEL))
    api_settings.profile_path.unlink()

    resp = await client.get("/api/questions/open")

    assert resp.status_code == 200
    assert resp.json() == {"groups": [], "barred": []}


async def test_the_route_needs_access_like_its_neighbours(settings: Settings) -> None:
    guarded = settings.model_copy(update={"access_team_domain": "myteam.cloudflareaccess.com"})
    async with client_with(guarded) as client:
        resp = await client.get("/api/questions/open")

    assert resp.status_code == 403


async def test_a_wording_that_fits_no_other_gets_its_own_group_without_a_call(
    sessions: async_sessionmaker[AsyncSession], llm: FakeLLM, settings: Settings, db: AsyncSession
) -> None:
    await MeaningIndex(sessions, llm, settings).place(
        ["are you willing to travel"], ["what is your preferred programming language"]
    )

    row = await db.get(QuestionMeaning, "are you willing to travel")
    assert row is not None
    assert row.decided_by == MeaningDecider.EXACT
    assert llm.calls == []


async def test_placing_needs_the_switch(
    sessions: async_sessionmaker[AsyncSession], llm: FakeLLM, settings: Settings, db: AsyncSession
) -> None:
    off = settings.model_copy(update={"reuse_by_meaning": False})
    await MeaningIndex(sessions, llm, off).place(["are you willing to travel"], [])

    assert await db.get(QuestionMeaning, "are you willing to travel") is None


async def test_a_wording_the_model_calls_different_gets_its_own_group(
    sessions: async_sessionmaker[AsyncSession], llm: FakeLLM, settings: Settings, db: AsyncSession
) -> None:
    group = uuid.uuid4()
    await cache(db, group, "which programming language do you prefer")
    llm.add(MeaningVerdicts, verdicts("none"))

    await MeaningIndex(sessions, llm, settings).place(
        ["what is your preferred programming language"],
        ["which programming language do you prefer"],
    )

    row = (await rows(db))["what is your preferred programming language"]
    assert row.decided_by == MeaningDecider.MODEL
    assert row.group_id != group


def verdicts(*ids: str) -> MeaningVerdicts:
    return MeaningVerdicts.model_validate(
        {"verdicts": [{"number": n, "same_as": i} for n, i in enumerate(ids, 1)]}
    )


async def prepare_language_form(harness: Harness, llm: FakeLLM) -> Application:
    harness.adapter.pages = [[text(LANGUAGE_AGAIN, key="#language")]]
    llm.add("DraftAnswers", {"answers": []})
    app = await harness.application()
    await harness.prepare(app, llm=llm)
    return app


async def rows(db: AsyncSession) -> dict[str, QuestionMeaning]:
    found = await db.scalars(select(QuestionMeaning).execution_options(populate_existing=True))
    return {row.wording: row for row in found}


async def test_a_new_wording_is_placed_at_the_end_of_prepare(
    harness: Harness, llm: FakeLLM, profile: Profile
) -> None:
    other = await waiting(harness.db, text(LANGUAGE), company="Globex")
    group = uuid.uuid4()
    await cache(harness.db, group, "which programming language do you prefer")
    llm.add(MeaningVerdicts, verdicts("k1"))

    app = await prepare_language_form(harness, llm)

    assert app.status in (ApplicationStatus.PENDING_REVIEW, ApplicationStatus.NEEDS_HUMAN)
    assert len(llm.calls_for(MeaningVerdicts)) == 1
    row = (await rows(harness.db))["what is your preferred programming language"]
    assert row.decided_by == MeaningDecider.MODEL
    assert row.group_id == group
    [together] = (await listed(harness.db, profile)).groups
    assert {f.application_id for f in together.fields} == {other.id, app.id}


async def test_a_wording_he_split_stays_split_at_the_end_of_prepare(
    harness: Harness, llm: FakeLLM
) -> None:
    await waiting(harness.db, text(LANGUAGE), company="Globex")
    split = uuid.uuid4()
    await cache(
        harness.db, split, "which programming language do you prefer", decider=MeaningDecider.HUMAN
    )

    await prepare_language_form(harness, llm)

    assert llm.calls_for(MeaningVerdicts) == []
    saved = await rows(harness.db)
    assert saved["which programming language do you prefer"].decided_by == MeaningDecider.HUMAN
    assert saved["which programming language do you prefer"].group_id == split
    assert saved["what is your preferred programming language"].group_id != split


async def test_an_llm_error_at_the_end_of_prepare_leaves_the_prepare_fine(
    harness: Harness, llm: FakeLLM
) -> None:
    await waiting(harness.db, text(LANGUAGE), company="Globex")
    await cache(harness.db, uuid.uuid4(), "which programming language do you prefer")
    llm.add(MeaningVerdicts, LLMError("bad reply"))

    app = await prepare_language_form(harness, llm)

    assert app.status in (ApplicationStatus.PENDING_REVIEW, ApplicationStatus.NEEDS_HUMAN)
    assert len(llm.calls_for(MeaningVerdicts)) == 1
    assert "what is your preferred programming language" not in await rows(harness.db)


async def test_two_new_wordings_on_different_forms_are_grouped_at_prepare(
    harness: Harness, llm: FakeLLM, profile: Profile
) -> None:
    other = await waiting(harness.db, text(LANGUAGE), company="Globex")
    llm.add(MeaningVerdicts, verdicts("k1"))

    app = await prepare_language_form(harness, llm)

    saved = await rows(harness.db)
    anchor = saved["which programming language do you prefer"]
    placed_here = saved["what is your preferred programming language"]
    assert anchor.decided_by == MeaningDecider.EXACT
    assert placed_here.decided_by == MeaningDecider.MODEL
    assert placed_here.group_id == anchor.group_id
    [together] = (await listed(harness.db, profile)).groups
    assert {f.application_id for f in together.fields} == {other.id, app.id}


async def test_two_matching_new_wordings_on_one_form_wait_for_a_later_prepare(
    harness: Harness, llm: FakeLLM, profile: Profile
) -> None:
    harness.adapter.pages = [
        [text(LANGUAGE_AGAIN, key="#language"), text(LANGUAGE_STRONGEST, key="#strongest")]
    ]
    llm.add("DraftAnswers", {"answers": []})
    app = await harness.application()

    await harness.prepare(app, llm=llm)

    # Neither is known to the other yet, so nothing is asked and neither is given a group.
    assert llm.calls_for(MeaningVerdicts) == []
    assert await rows(harness.db) == {}
    assert len((await listed(harness.db, profile)).groups) == 2


async def test_placement_failing_leaves_the_prepare_fine(
    harness: Harness, llm: FakeLLM, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def broken(*args: object) -> None:
        raise RuntimeError("unexpected")

    monkeypatch.setattr(MeaningIndex, "place", broken)
    await waiting(harness.db, text(LANGUAGE), company="Globex")
    harness.adapter.pages = [[text(LANGUAGE_AGAIN, key="#language")]]
    llm.add("DraftAnswers", {"answers": []})
    app = await harness.application()

    form = await harness.prepare(app, llm=llm)

    assert form is not None
    assert app.status is ApplicationStatus.PENDING_REVIEW
