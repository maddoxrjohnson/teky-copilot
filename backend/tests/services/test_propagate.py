import asyncio
import uuid
from pathlib import Path

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from teky.apply.form import FormField
from teky.apply.profile import Profile, load_profile
from teky.apply.sheet import Answer, Reused
from teky.config import REPO_ROOT, Settings
from teky.db.models import Application, Event, PreparedForm
from teky.domain.applications import ApplicationStatus
from teky.domain.enums import EntityType
from teky.llm.fake import FakeLLM
from teky.services.applying import DRY_RUN_REASON, AnswerEdit, edit_answers
from teky.services.applying.prepared_forms import CLEARED, form_sheet
from teky.services.applying.propagate import (
    Propagated,
    UnknownGroup,
    _fitted,
    answer_group,
    propagate,
)
from teky.services.open_questions import open_questions
from teky.storage.yaml_files import write_yaml
from tests.services.form_fakes import Harness
from tests.services.test_open_questions import answer, cache, radio, text, waiting

pytestmark = pytest.mark.db

TRAVEL = "Are you willing to travel?"
TRAVEL_AGAIN = "Would you be open to traveling for work?"
LANGUAGE = "Which programming language do you prefer?"
MIN_CONFIDENCE = 0.75


@pytest.fixture
def profile() -> Profile:
    made_up = load_profile(REPO_ROOT / "profile.example.yaml")
    return made_up.model_copy(update={"answer_bank": [], "ask_each_time": []})


async def travel_group(db: AsyncSession) -> None:
    await cache(
        db, uuid.uuid4(), "are you willing to travel", "would you be open to traveling for work"
    )


async def answered(
    db: AsyncSession, app: Application, key: str, value: str | list[str] | None
) -> Propagated:
    await edit_answers(db, app, [AnswerEdit(field_key=key, value=value)])
    return await propagate(db, app, key, profile_of(), MIN_CONFIDENCE)


def profile_of() -> Profile:
    made_up = load_profile(REPO_ROOT / "profile.example.yaml")
    return made_up.model_copy(update={"answer_bank": [], "ask_each_time": []})


async def answer_on(db: AsyncSession, app: Application, key: str = "#q") -> Answer | None:
    form = await db.scalar(
        select(PreparedForm)
        .where(PreparedForm.application_id == app.id)
        .execution_options(populate_existing=True)
    )
    assert form is not None
    return form_sheet(form).answer_for(key)


async def events(db: AsyncSession, app: Application, kind: str) -> list[dict[str, object]]:
    found = await db.scalars(
        select(Event.payload)
        .where(
            Event.entity_type == EntityType.APPLICATION,
            Event.entity_id == app.id,
            Event.kind == kind,
        )
        .order_by(Event.created_at)
    )
    return list(found)


async def test_his_answer_is_copied_to_the_same_question_open_on_other_forms(
    db: AsyncSession,
) -> None:
    source = await waiting(db, radio(TRAVEL))
    reworded = await waiting(db, radio(TRAVEL_AGAIN), company="Globex")
    guessed = await waiting(
        db, radio(TRAVEL), answers=[answer("#q", "No", confidence=0.5)], company="Initech"
    )
    meant = answer("#q", "No", source="answer_bank", confidence=0.8).model_copy(
        update={"reused": Reused(wording="are you willing to travel", how="meaning")}
    )
    from_bank = await waiting(db, radio(TRAVEL), answers=[meant], company="Umbrella")
    other_question = await waiting(db, text(LANGUAGE), company="Hooli")
    await travel_group(db)

    result = await answered(db, source, "#q", "Yes")

    assert [(f.application_id, f.company, f.field_key) for f in result.filled] == [
        (reworded.id, "Globex", "#q"),
        (guessed.id, "Initech", "#q"),
        (from_bank.id, "Umbrella", "#q"),
    ]
    assert result.skipped == []
    for app in (reworded, guessed, from_bank):
        copied = await answer_on(db, app)
        assert copied is not None
        assert (copied.value, copied.source, copied.confidence) == ("Yes", "human", 1.0)
        assert copied.reused == Reused(
            wording=TRAVEL, how="copied", from_application=source.id, company="Acme"
        )
        assert copied.rationale == "your answer, copied from Acme's application"
    form = await db.scalar(select(PreparedForm).where(PreparedForm.application_id == reworded.id))
    assert form is not None
    assert form.unanswered == []
    assert form.edited_at is not None
    assert await answer_on(db, other_question) is None


async def test_a_choice_is_copied_in_the_other_forms_own_spelling(db: AsyncSession) -> None:
    source = await waiting(db, radio(TRAVEL))
    other = await waiting(db, radio(TRAVEL, options=["yes", "no"]), company="Globex")

    result = await answered(db, source, "#q", "Yes")

    assert [f.application_id for f in result.filled] == [other.id]
    copied = await answer_on(db, other)
    assert copied is not None
    assert copied.value == "yes"


async def test_his_own_answer_and_a_field_he_cleared_are_never_touched(db: AsyncSession) -> None:
    source = await waiting(db, radio(TRAVEL))
    his = await waiting(db, radio(TRAVEL), answers=[answer("#q", "No", "human", 1.0)])
    cleared = await waiting(db, radio(TRAVEL), reason=CLEARED)
    sure = await waiting(db, radio(TRAVEL), answers=[answer("#q", "No", confidence=0.9)])

    result = await answered(db, source, "#q", "Yes")

    assert result == Propagated(filled=[], skipped=[])
    mine = await answer_on(db, his)
    assert mine is not None
    assert (mine.value, mine.reused) == ("No", None)
    assert await answer_on(db, cleared) is None
    kept = await answer_on(db, sure)
    assert kept is not None
    assert (kept.value, kept.source) == ("No", "llm")


@pytest.mark.parametrize(
    "status", [ApplicationStatus.APPROVED, ApplicationStatus.SUBMITTED, ApplicationStatus.TAILORED]
)
async def test_a_form_no_longer_waiting_for_him_is_untouched(
    db: AsyncSession, status: ApplicationStatus
) -> None:
    source = await waiting(db, radio(TRAVEL))
    done = await waiting(db, radio(TRAVEL), status=status)
    held = await waiting(db, radio(TRAVEL), status=ApplicationStatus.NEEDS_HUMAN)

    result = await answered(db, source, "#q", "Yes")

    assert [f.application_id for f in result.filled] == [held.id]
    assert await answer_on(db, done) is None


@pytest.mark.parametrize("barred_at", ["source", "target"])
async def test_a_question_barred_from_reuse_is_neither_copied_from_nor_to(
    db: AsyncSession, barred_at: str
) -> None:
    onsite = "Are you willing to work on site at Northwind?"
    source = await waiting(
        db, radio(onsite), company="Northwind Traders" if barred_at == "source" else "Acme"
    )
    target = await waiting(
        db, radio(onsite), company="Northwind Traders" if barred_at == "target" else "Globex"
    )

    result = await answered(db, source, "#q", "Yes")

    assert result.filled == []
    assert await answer_on(db, target) is None


@pytest.mark.parametrize(
    "field",
    [
        FormField(
            key="#q", label="I agree to the privacy policy", kind="checkbox", options=["I agree"]
        ),
        text("What are your salary expectations?"),
    ],
)
async def test_consents_and_pay_are_never_copied(db: AsyncSession, field: FormField) -> None:
    source = await waiting(db, field)
    target = await waiting(db, field, company="Globex")
    value: str | list[str] = ["I agree"] if field.kind == "checkbox" else "120000"

    result = await answered(db, source, "#q", value)

    assert result == Propagated(filled=[], skipped=[])
    assert await answer_on(db, target) is None


async def test_changing_his_answer_again_updates_its_earlier_copies(db: AsyncSession) -> None:
    source = await waiting(db, radio(TRAVEL))
    other = await waiting(db, radio(TRAVEL), company="Globex")
    await answered(db, source, "#q", "Yes")

    result = await answered(db, source, "#q", "No")

    assert [f.application_id for f in result.filled] == [other.id]
    copied = await answer_on(db, other)
    assert copied is not None
    assert copied.value == "No"


async def test_clearing_his_answer_copies_nothing(db: AsyncSession) -> None:
    source = await waiting(db, radio(TRAVEL))
    other = await waiting(db, radio(TRAVEL), company="Globex")
    await answered(db, source, "#q", "Yes")

    result = await answered(db, source, "#q", None)

    assert result == Propagated(filled=[], skipped=[])
    copied = await answer_on(db, other)
    assert copied is not None
    assert copied.value == "Yes"


async def test_copying_is_recorded_on_both_sides(db: AsyncSession) -> None:
    source = await waiting(db, radio(TRAVEL))
    other = await waiting(db, radio(TRAVEL), company="Globex")

    await answered(db, source, "#q", "Yes")

    assert await events(db, other, "answers_edited") == [
        {"fields": ["#q"], "actor": "copied", "from_application": str(source.id)}
    ]
    assert await events(db, source, "answers_propagated") == [
        {
            "field": "#q",
            "filled": [{"application_id": str(other.id), "field_key": "#q"}],
            "skipped": [],
        }
    ]


async def test_nothing_copied_records_no_propagation(db: AsyncSession) -> None:
    source = await waiting(db, radio(TRAVEL))

    await answered(db, source, "#q", "Yes")

    assert await events(db, source, "answers_propagated") == []


async def test_a_form_being_edited_elsewhere_is_skipped_and_said_so(
    committed: async_sessionmaker[AsyncSession], profile: Profile
) -> None:
    async with committed() as session, session.begin():
        source = await waiting(session, radio(TRAVEL))
        busy = await waiting(session, radio(TRAVEL), company="Globex")
        free = await waiting(session, radio(TRAVEL), company="Initech")

    async with committed() as holder, holder.begin():
        await holder.get_one(Application, busy.id, with_for_update=True)
        async with committed() as session, session.begin():
            app = await session.get_one(Application, source.id)
            await edit_answers(session, app, [AnswerEdit(field_key="#q", value="Yes")])
            result = await asyncio.wait_for(
                propagate(session, app, "#q", profile, MIN_CONFIDENCE), 10
            )

    assert [f.application_id for f in result.filled] == [free.id]
    assert [(s.application_id, s.company, s.field_key, s.why) for s in result.skipped] == [
        (busy.id, "Globex", "#q", "being edited, try again")
    ]
    async with committed() as session:
        assert await answer_on(session, busy) is None


async def test_the_questions_page_answers_every_open_field_of_a_group(
    db: AsyncSession, profile: Profile
) -> None:
    first = await waiting(db, radio(TRAVEL))
    second = await waiting(db, radio(TRAVEL_AGAIN), company="Globex")
    await waiting(db, radio(TRAVEL), answers=[answer("#q", "No", "human", 1.0)])
    await travel_group(db)
    [group] = (await open_questions(db, profile, MIN_CONFIDENCE)).groups

    result = await answer_group(db, group.id, "Yes", profile, MIN_CONFIDENCE)

    assert [f.application_id for f in result.filled] == [first.id, second.id]
    copied = await answer_on(db, second)
    assert copied is not None
    assert copied.reused == Reused(wording=TRAVEL, how="copied", from_application=None)
    assert copied.rationale == "your answer, from the questions page"
    assert await events(db, second, "answers_edited") == [
        {"fields": ["#q"], "actor": "copied", "from_application": None}
    ]


async def test_a_value_that_isnt_an_option_on_the_form_is_skipped_as_options_differ(
    db: AsyncSession, profile: Profile
) -> None:
    app = await waiting(db, radio(TRAVEL))
    [group] = (await open_questions(db, profile, MIN_CONFIDENCE)).groups

    result = await answer_group(db, group.id, "Sometimes", profile, MIN_CONFIDENCE)

    assert result.filled == []
    assert [(s.application_id, s.why) for s in result.skipped] == [(app.id, "options differ")]
    assert await answer_on(db, app) is None


async def test_several_choices_are_copied_option_by_option(
    db: AsyncSession, profile: Profile
) -> None:
    langs = ["Python", "Go", "Rust"]
    field = FormField(key="#q", label=LANGUAGE, kind="checkbox", options=langs)
    first = await waiting(db, field)
    second = await waiting(db, field.model_copy(update={"options": ["python", "go", "rust"]}))
    [group] = (await open_questions(db, profile, MIN_CONFIDENCE)).groups

    result = await answer_group(db, group.id, ["Python", "Rust"], profile, MIN_CONFIDENCE)

    assert [f.application_id for f in result.filled] == [first.id, second.id]
    copied = await answer_on(db, second)
    assert copied is not None
    assert copied.value == ["python", "rust"]
    missing = await answer_group(db, group.id, ["Python", "Java"], profile, MIN_CONFIDENCE)
    assert [s.why for s in missing.skipped] == ["options differ"] * 2


async def test_an_unknown_group_is_refused(db: AsyncSession, profile: Profile) -> None:
    await waiting(db, radio(TRAVEL))

    with pytest.raises(UnknownGroup):
        await answer_group(db, "nosuchgroup", "Yes", profile, MIN_CONFIDENCE)


async def test_a_copied_answer_is_kept_with_where_it_came_from_when_prepared_again(
    harness: Harness,
) -> None:
    app = await harness.application()
    await harness.prepare(app)
    await edit_answers(harness.db, app, [AnswerEdit(field_key="#heard", value="Referral")])
    form = await harness.form(app)
    copied = Reused(wording="How did you hear about us?", how="copied", from_application=None)
    form.answers = [
        {**a, "reused": copied.model_dump(mode="json")} if a["field_key"] == "#heard" else a
        for a in form.answers
    ]
    await harness.db.flush()

    await harness.prepare(app)

    refilled = {a.field_key: a for a in harness.adapter.fills[-1]}
    assert (refilled["#heard"].source, refilled["#heard"].reused) == ("human", copied)
    stored = form_sheet(await harness.form(app)).answer_for("#heard")
    assert stored is not None
    assert stored.reused == copied


@pytest.fixture
def api_settings(settings: Settings, tmp_path: Path, profile: Profile) -> Settings:
    path = tmp_path / "profile.yaml"
    write_yaml(path, profile)
    return settings.model_copy(update={"profile_path": path, "demo": False})


async def test_an_edit_in_review_copies_it_and_says_where(
    client: httpx.AsyncClient, db: AsyncSession, llm: FakeLLM
) -> None:
    source = await waiting(db, radio(TRAVEL))
    other = await waiting(db, radio(TRAVEL), company="Globex")

    resp = await client.patch(
        f"/api/applications/{source.id}/answers",
        json={"answers": [{"field_key": "#q", "value": "Yes"}]},
    )

    assert resp.status_code == 200
    assert resp.json()["propagated"] == {
        "filled": [{"application_id": str(other.id), "company": "Globex", "field_key": "#q"}],
        "skipped": [],
    }
    copied = await answer_on(db, other)
    assert copied is not None
    assert copied.value == "Yes"
    assert llm.calls == []


async def test_an_edit_without_a_profile_copies_nothing(
    client: httpx.AsyncClient, db: AsyncSession, api_settings: Settings
) -> None:
    source = await waiting(db, radio(TRAVEL))
    other = await waiting(db, radio(TRAVEL), company="Globex")
    api_settings.profile_path.unlink()

    resp = await client.patch(
        f"/api/applications/{source.id}/answers",
        json={"answers": [{"field_key": "#q", "value": "Yes"}]},
    )

    assert resp.status_code == 200
    assert resp.json()["propagated"] == {"filled": [], "skipped": []}
    assert await answer_on(db, other) is None


async def test_the_prepared_form_says_nothing_was_copied(
    client: httpx.AsyncClient, db: AsyncSession
) -> None:
    source = await waiting(db, radio(TRAVEL))

    resp = await client.get(f"/api/applications/{source.id}/prepared")

    assert resp.json()["propagated"] == {"filled": [], "skipped": []}


async def test_the_questions_route_answers_a_group(
    client: httpx.AsyncClient, db: AsyncSession, llm: FakeLLM
) -> None:
    app = await waiting(db, radio(TRAVEL))
    [group] = (await client.get("/api/questions/open")).json()["groups"]

    resp = await client.post(f"/api/questions/{group['id']}/answer", json={"value": "Yes"})

    assert resp.status_code == 200
    assert resp.json() == {
        "filled": [{"application_id": str(app.id), "company": "Acme", "field_key": "#q"}],
        "skipped": [],
    }
    assert llm.calls == []


async def test_the_questions_route_refuses_an_unknown_group(
    client: httpx.AsyncClient, db: AsyncSession
) -> None:
    await waiting(db, radio(TRAVEL))

    resp = await client.post("/api/questions/nosuchgroup/answer", json={"value": "Yes"})

    assert resp.status_code == 404


LANGUAGES = ["C", "C++", "C#", "Python"]


@pytest.mark.parametrize(("value", "copied"), [("C++", "C++"), ("C#", "C#"), ("C", "C")])
async def test_a_language_with_a_plus_or_hash_is_copied_as_itself(
    db: AsyncSession, value: str, copied: str
) -> None:
    source = await waiting(db, radio(LANGUAGE, options=LANGUAGES))
    other = await waiting(db, radio(LANGUAGE, options=LANGUAGES), company="Globex")

    result = await answered(db, source, "#q", value)

    assert [f.application_id for f in result.filled] == [other.id]
    target = await answer_on(db, other)
    assert target is not None
    assert target.value == copied


async def test_several_languages_with_a_plus_or_hash_are_copied_as_themselves(
    db: AsyncSession,
) -> None:
    field = FormField(key="#q", label=LANGUAGE, kind="checkbox", options=LANGUAGES)
    source = await waiting(db, field)
    other = await waiting(db, field, company="Globex")

    await answered(db, source, "#q", ["C#", "Python"])

    target = await answer_on(db, other)
    assert target is not None
    assert target.value == ["C#", "Python"]


@pytest.mark.parametrize(
    ("first", "second"), [(["C", "Python"], ["C++", "Python"]), (["10", "5"], ["10+", "5"])]
)
async def test_options_told_apart_by_a_plus_or_hash_are_different_questions(
    db: AsyncSession, profile: Profile, first: list[str], second: list[str]
) -> None:
    await waiting(db, radio(LANGUAGE, options=first))
    await waiting(db, radio(LANGUAGE, options=second), company="Globex")

    assert len((await open_questions(db, profile, MIN_CONFIDENCE)).groups) == 2


@pytest.mark.parametrize(
    ("options", "value", "fitted"),
    [
        (["C", "C++"], "c++", "C++"),
        (["10", "10+"], "10+", "10+"),
        (["10", "Python"], "10+", None),
        (["C", "Python"], "C#", None),
        (["Yes", "YES"], "yes", None),
    ],
)
def test_an_option_is_taken_only_when_it_is_the_value(
    options: list[str], value: str, fitted: str | None
) -> None:
    assert _fitted(radio(LANGUAGE, options=options), value) == fitted
    several = FormField(key="#q", label=LANGUAGE, kind="checkbox", options=options)
    assert _fitted(several, [value]) == (None if fitted is None else [fitted])


async def test_an_answer_naming_his_company_is_not_copied_to_another(db: AsyncSession) -> None:
    source = await waiting(db, text(TRAVEL))
    other = await waiting(db, text(TRAVEL), company="Globex")

    result = await answered(db, source, "#q", "Yes, happy to travel to Acme's client sites")

    assert result == Propagated(filled=[], skipped=[])
    assert await answer_on(db, other) is None


async def test_a_questions_page_answer_naming_a_company_is_copied_nowhere(
    db: AsyncSession, profile: Profile
) -> None:
    acme = await waiting(db, text(TRAVEL))
    globex = await waiting(db, text(TRAVEL), company="Globex")
    [group] = (await open_questions(db, profile, MIN_CONFIDENCE)).groups

    result = await answer_group(
        db, group.id, "Yes, happy to travel to Acme's client sites", profile, MIN_CONFIDENCE
    )

    assert result.filled == []
    assert [(s.application_id, s.why) for s in result.skipped] == [
        (acme.id, "the answer names Acme"),
        (globex.id, "the answer names Acme"),
    ]


@pytest.mark.parametrize("value", ["", "   "])
async def test_an_empty_answer_is_not_copied(db: AsyncSession, value: str) -> None:
    source = await waiting(db, text(TRAVEL))
    other = await waiting(db, text(TRAVEL), company="Globex")

    result = await answered(db, source, "#q", value)

    assert result == Propagated(filled=[], skipped=[])
    assert await answer_on(db, other) is None


async def test_a_form_checked_in_a_dry_run_is_left_for_him_to_change_there(
    db: AsyncSession,
) -> None:
    source = await waiting(db, radio(TRAVEL))
    checked = await waiting(db, radio(TRAVEL), status=ApplicationStatus.NEEDS_HUMAN)
    checked.failure_reason = DRY_RUN_REASON
    held = await waiting(db, radio(TRAVEL), status=ApplicationStatus.NEEDS_HUMAN)
    await db.flush()

    result = await answered(db, source, "#q", "Yes")

    assert [f.application_id for f in result.filled] == [held.id]
    assert [(s.application_id, s.why) for s in result.skipped] == [
        (checked.id, "already checked in a dry run; change it there")
    ]
    assert await answer_on(db, checked) is None


async def test_a_form_submitted_into_a_captcha_is_left_for_him_to_finish_there(
    db: AsyncSession,
) -> None:
    source = await waiting(db, radio(TRAVEL))
    submitted = await waiting(db, radio(TRAVEL), status=ApplicationStatus.CAPTCHA)

    result = await answered(db, source, "#q", "Yes")

    assert result.filled == []
    assert [(s.application_id, s.why) for s in result.skipped] == [
        (submitted.id, "already submitted into a CAPTCHA; finish it there")
    ]
    assert await answer_on(db, submitted) is None


async def test_without_reuse_by_meaning_only_the_same_wording_is_copied(
    db: AsyncSession, profile: Profile
) -> None:
    source = await waiting(db, radio(TRAVEL))
    same = await waiting(db, radio(TRAVEL), company="Globex")
    await waiting(db, radio(TRAVEL_AGAIN), company="Initech")
    await travel_group(db)

    result = await propagate_off(db, source)

    assert [f.application_id for f in result.filled] == [same.id]
    listed = await open_questions(db, profile, MIN_CONFIDENCE, by_meaning=False)
    assert len(listed.groups) == 2


async def propagate_off(db: AsyncSession, app: Application) -> Propagated:
    await edit_answers(db, app, [AnswerEdit(field_key="#q", value="Yes")])
    return await propagate(db, app, "#q", profile_of(), MIN_CONFIDENCE, by_meaning=False)


async def test_an_edit_with_a_broken_profile_is_still_saved(
    client: httpx.AsyncClient, db: AsyncSession, api_settings: Settings
) -> None:
    source = await waiting(db, radio(TRAVEL))
    other = await waiting(db, radio(TRAVEL), company="Globex")
    api_settings.profile_path.write_text("answer_bank: [unclosed\n")

    resp = await client.patch(
        f"/api/applications/{source.id}/answers",
        json={"answers": [{"field_key": "#q", "value": "Yes"}]},
    )

    assert resp.status_code == 200
    assert resp.json()["propagated"] == {"filled": [], "skipped": []}
    mine = await answer_on(db, source)
    assert mine is not None
    assert mine.value == "Yes"
    assert await answer_on(db, other) is None


async def test_the_questions_route_groups_by_wording_without_reuse_by_meaning(
    client: httpx.AsyncClient, db: AsyncSession, api_settings: Settings
) -> None:
    await waiting(db, radio(TRAVEL))
    await waiting(db, radio(TRAVEL_AGAIN), company="Globex")
    await travel_group(db)
    api_settings.reuse_by_meaning = False

    resp = await client.get("/api/questions/open")

    assert len(resp.json()["groups"]) == 2
