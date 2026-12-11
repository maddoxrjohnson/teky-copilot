import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from teky.apply.answers import bank_answer
from teky.apply.form import FormField
from teky.apply.profile import BankAnswer, load_profile
from teky.apply.sheet import Unanswered
from teky.config import REPO_ROOT, Settings
from teky.db.models import Application, PreparedForm
from teky.domain.applications import ApplicationStatus
from teky.services.workflow import transition_application
from teky.storage.yaml_files import write_yaml
from tests.clients import client_with
from tests.factories import make_application

pytestmark = pytest.mark.db

YES_NO = ["Yes", "No"]
LICENSE = "Do you have a valid driver's license?"
FIELDS = [
    FormField(key="#license", label=LICENSE, kind="radio", options=YES_NO),
    FormField(key="#notice", label="What is your notice period, in weeks?", kind="text"),
    FormField(key="#before", label="Have you worked at Acme before?", kind="radio", options=YES_NO),
    FormField(key="#draws", label="Describe a project you are proud of.", kind="textarea"),
    FormField(key="#gender", label="Gender", kind="select", options=["Male", "Female", "Decline"]),
    FormField(key="#resume", label="Resume/CV", kind="file"),
    FormField(
        key="#languages",
        label="Which languages do you speak fluently?",
        kind="checkbox",
        options=["English", "Spanish", "French"],
    ),
    FormField(key="#explain", label="If yes, please explain", kind="text"),
    FormField(key="#heard", label="How did you hear about this job?", kind="text"),
]
HAND_WRITTEN = BankAnswer(patterns=["What is your favourite colour?"], answer="Teal")


CONSENT = FormField(
    key='input[type=radio][name$="__systemfield_recording_consent"]',
    label="Interview Recording Consent",
    kind="radio",
    required=True,
    options=["Yes, I consent to be recorded", "Opt out of recording"],
)


@pytest.fixture
def api_settings(request: pytest.FixtureRequest, settings: Settings, tmp_path: Path) -> Settings:
    path = tmp_path / "profile.yaml"
    profile = load_profile(REPO_ROOT / "profile.example.yaml")
    write_yaml(path, profile.model_copy(update={"answer_bank": [HAND_WRITTEN]}))
    update = {"profile_path": path, "demo": False, **getattr(request, "param", {})}
    return settings.model_copy(update=update)


async def prepared(
    db: AsyncSession, fields: list[FormField] = FIELDS, adapter: str = "greenhouse"
) -> Application:
    app = await make_application(db, status=ApplicationStatus.TAILORED)
    await transition_application(db, app, ApplicationStatus.PENDING_REVIEW)
    db.add(
        PreparedForm(
            application_id=app.id,
            resume_version_id=app.resume_version_id,
            adapter=adapter,
            form_url="https://boards.greenhouse.io/acme/jobs/1",
            fields=[f.model_dump(mode="json") for f in fields],
            answers=[],
            unanswered=[
                Unanswered(field_key=f.key, reason="no rule or saved answer fits").model_dump()
                for f in fields
            ],
            blockers=[],
            fill_report=[],
            prepared_at=datetime.now(UTC),
        )
    )
    await db.flush()
    return app


async def patch(client: httpx.AsyncClient, app: Application, *edits: Any) -> httpx.Response:
    return await client.patch(f"/api/applications/{app.id}/answers", json={"answers": edits})


def remembered(settings: Settings) -> list[BankAnswer]:
    return [e for e in load_profile(settings.profile_path).answer_bank if e != HAND_WRITTEN]


def field(label: str) -> FormField:
    return FormField(key="#q", label=label, kind="select", options=YES_NO)


async def test_a_remembered_answer_answers_the_same_wording_for_another_company(
    client: httpx.AsyncClient, db: AsyncSession, api_settings: Settings
) -> None:
    app = await prepared(db)

    resp = await patch(client, app, {"field_key": "#license", "value": "Yes", "remember": True})

    assert resp.status_code == 200
    assert [e.model_dump() for e in remembered(api_settings)] == [
        {
            "patterns": ["do you have a valid driver s license"],
            "answer": "Yes",
            "kind": "choice",
            "question": None,
            "strict": True,
            "field": None,
        }
    ]
    bank = load_profile(api_settings.profile_path).answer_bank
    same = bank_answer(field(LICENSE), bank, "Globex")
    assert same is not None
    assert same.value == "Yes"
    assert bank_answer(field("Do you not have a valid driver's license?"), bank, "Globex") is None


async def test_a_text_answer_is_remembered(
    client: httpx.AsyncClient, db: AsyncSession, api_settings: Settings
) -> None:
    app = await prepared(db)

    resp = await patch(client, app, {"field_key": "#notice", "value": "Two", "remember": True})

    assert resp.status_code == 200
    [entry] = remembered(api_settings)
    assert (entry.patterns, entry.answer, entry.kind, entry.strict) == (
        ["what is your notice period in weeks"],
        "Two",
        "text",
        True,
    )


async def test_saving_the_same_wording_again_replaces_the_remembered_answer(
    client: httpx.AsyncClient, db: AsyncSession, api_settings: Settings
) -> None:
    app = await prepared(db)
    await patch(client, app, {"field_key": "#license", "value": "No", "remember": True})

    resp = await patch(client, app, {"field_key": "#license", "value": "Yes", "remember": True})

    assert resp.status_code == 200
    assert [e.answer for e in remembered(api_settings)] == ["Yes"]
    assert HAND_WRITTEN in load_profile(api_settings.profile_path).answer_bank


async def test_an_answer_not_marked_to_remember_is_not_saved(
    client: httpx.AsyncClient, db: AsyncSession, api_settings: Settings
) -> None:
    app = await prepared(db)
    before = api_settings.profile_path.read_bytes()

    resp = await patch(client, app, {"field_key": "#license", "value": "No"})

    assert resp.status_code == 200
    assert api_settings.profile_path.read_bytes() == before


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("#gender", "Female"),
        ("#resume", "resume.pdf"),
        ("#languages", ["English", "Spanish"]),
        ("#before", "No"),
        ("#notice", "Whatever suits Acme"),
        ("#explain", "Ten years of it."),
        ("#heard", "A friend"),
    ],
    ids=[
        "eeo",
        "file",
        "several_boxes",
        "names_the_company",
        "answer_names_the_company",
        "no_question_in_label",
        "where_the_job_was_seen",
    ],
)
async def test_some_answers_are_never_remembered(
    client: httpx.AsyncClient,
    db: AsyncSession,
    api_settings: Settings,
    key: str,
    value: str | list[str],
) -> None:
    app = await prepared(db)
    before = api_settings.profile_path.read_bytes()

    resp = await patch(
        client,
        app,
        {"field_key": "#license", "value": "No"},
        {"field_key": key, "value": value, "remember": True},
    )

    assert resp.status_code == 422
    # A file is refused as an edit; the rest only for next time, which he can untick.
    assert resp.json()["code"] == ("invalid_answer" if key == "#resume" else "not_rememberable")
    assert api_settings.profile_path.read_bytes() == before
    form = (await client.get(f"/api/applications/{app.id}/prepared")).json()
    assert form["answers"] == []


BARRED = [
    FormField(
        key="#privacy",
        label="I have read and agree to the Privacy Policy",
        kind="checkbox",
        options=["I agree"],
    ),
    FormField(
        key="#sms",
        label="Would you like to receive text message updates about your application?",
        kind="radio",
        options=YES_NO,
    ),
    FormField(
        key="#employed",
        label="Have you ever been employed by this organization before?",
        kind="radio",
        options=YES_NO,
    ),
    FormField(
        key="#relatives",
        label="Do you have any relatives employed at this company?",
        kind="radio",
        options=YES_NO,
    ),
    FormField(
        key="#tools",
        label="Which of these tools have you used at work?",
        kind="checkbox",
        options=["Excel", "Tableau", "Looker"],
    ),
]


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("#privacy", ["I agree"]),
        ("#sms", "Yes"),
        ("#employed", "Yes"),
        ("#relatives", "Yes"),
        ("#tools", ["Excel"]),
    ],
    ids=["lone_privacy_box", "sms", "employed_here", "relatives_here", "one_of_several_picks"],
)
async def test_answers_that_must_not_fill_another_form_are_neither_offered_nor_remembered(
    client: httpx.AsyncClient,
    db: AsyncSession,
    api_settings: Settings,
    key: str,
    value: str | list[str],
) -> None:
    app = await prepared(db, BARRED)
    before = api_settings.profile_path.read_bytes()

    form = (await client.get(f"/api/applications/{app.id}/prepared")).json()
    resp = await patch(client, app, {"field_key": key, "value": value, "remember": True})

    assert not {f["key"]: f["rememberable"] for f in form["fields"]}[key]
    assert resp.status_code == 422
    assert resp.json()["code"] == "not_rememberable"
    assert api_settings.profile_path.read_bytes() == before


async def test_the_tick_starts_unticked_where_a_mistake_costs_more_than_asking_again(
    client: httpx.AsyncClient, db: AsyncSession
) -> None:
    authorized = FormField(
        key="#authorized",
        label="Are you legally authorized to work in the United States?",
        kind="radio",
        options=YES_NO,
    )
    app = await prepared(db, [*FIELDS, CONSENT, authorized])

    resp = await client.get(f"/api/applications/{app.id}/prepared")

    fields = {f["key"]: f for f in resp.json()["fields"]}
    assert fields["#license"]["remember_by_default"]
    assert fields["#notice"]["remember_by_default"]
    for key in (CONSENT.key, "#authorized"):
        assert fields[key]["rememberable"]
        assert not fields[key]["remember_by_default"]


async def test_the_prepared_form_says_which_answers_can_be_remembered(
    client: httpx.AsyncClient, db: AsyncSession
) -> None:
    app = await prepared(db)

    resp = await client.get(f"/api/applications/{app.id}/prepared")

    flags = {f["key"]: f["rememberable"] for f in resp.json()["fields"]}
    # An essay is written for each job, and one pick of several would leave out the rest.
    assert [k for k, ok in flags.items() if ok] == ["#license", "#notice"]


@pytest.mark.parametrize("api_settings", [{"demo": True}], indirect=True)
async def test_the_demo_offers_to_remember_no_answer(
    client: httpx.AsyncClient, db: AsyncSession
) -> None:
    app = await prepared(db)

    resp = await client.get(f"/api/applications/{app.id}/prepared")

    assert not any(f["rememberable"] for f in resp.json()["fields"])


async def test_the_demo_remembers_no_answer(api_settings: Settings) -> None:
    before = api_settings.profile_path.read_bytes()
    async with client_with(api_settings.model_copy(update={"demo": True})) as c:
        resp = await c.patch(
            f"/api/applications/{uuid.uuid4()}/answers",
            json={"answers": [{"field_key": "#license", "value": "No", "remember": True}]},
        )
        forget = await c.delete("/api/answers/remembered", params={"wording": "anything"})
    assert resp.status_code == 409
    assert forget.status_code == 409
    assert api_settings.profile_path.read_bytes() == before


async def test_a_remembered_answer_is_listed_and_can_be_forgotten(
    client: httpx.AsyncClient, db: AsyncSession, api_settings: Settings
) -> None:
    app = await prepared(db)
    await patch(client, app, {"field_key": "#license", "value": "Yes", "remember": True})
    wording = "do you have a valid driver s license"

    listed = (await client.get("/api/answers/questions")).json()["remembered"]
    resp = await client.delete("/api/answers/remembered", params={"wording": wording})
    again = await client.delete("/api/answers/remembered", params={"wording": wording})

    assert listed == [{"wording": wording, "answer": "Yes"}]
    assert resp.status_code == 204
    assert again.status_code == 404
    assert remembered(api_settings) == []
    assert HAND_WRITTEN in load_profile(api_settings.profile_path).answer_bank


async def test_his_first_recording_consent_answer_is_saved_without_the_remember_tick(
    client: httpx.AsyncClient, db: AsyncSession, api_settings: Settings
) -> None:
    app = await prepared(db, [CONSENT], adapter="ashby")
    opt_out, consent = CONSENT.options[1], CONSENT.options[0]

    resp = await patch(client, app, {"field_key": CONSENT.key, "value": opt_out})

    assert resp.status_code == 200
    assert [e.model_dump() for e in remembered(api_settings)] == [
        {
            "patterns": ["interview recording consent"],
            "answer": opt_out,
            "kind": "choice",
            "question": None,
            "strict": True,
            "field": "_systemfield_recording_consent",
        }
    ]
    # A later edit on this form doesn't silently replace what he chose first.
    await patch(client, app, {"field_key": CONSENT.key, "value": consent})
    assert [e.answer for e in remembered(api_settings)] == [opt_out]

    await patch(client, app, {"field_key": CONSENT.key, "value": consent, "remember": True})
    assert [e.answer for e in remembered(api_settings)] == [consent]
    assert HAND_WRITTEN in load_profile(api_settings.profile_path).answer_bank

    wording = "interview recording consent"
    listed = (await client.get("/api/answers/questions")).json()["remembered"]
    forget = await client.delete("/api/answers/remembered", params={"wording": wording})
    assert listed == [{"wording": wording, "answer": consent}]
    assert forget.status_code == 204
    assert remembered(api_settings) == []


async def test_recording_consent_pick_replaces_a_saved_answer_the_form_lacks(
    client: httpx.AsyncClient, db: AsyncSession, api_settings: Settings
) -> None:
    stale = BankAnswer(
        patterns=["interview recording consent"],
        answer="Decline to be recorded",
        kind="choice",
        strict=True,
        field="_systemfield_recording_consent",
    )
    profile = load_profile(api_settings.profile_path)
    write_yaml(
        api_settings.profile_path,
        profile.model_copy(update={"answer_bank": [*profile.answer_bank, stale]}),
    )
    app = await prepared(db, [CONSENT], adapter="ashby")

    resp = await patch(client, app, {"field_key": CONSENT.key, "value": CONSENT.options[1]})

    assert resp.status_code == 200
    assert [e.answer for e in remembered(api_settings)] == [CONSENT.options[1]]


@pytest.mark.parametrize("api_settings", [{"demo": True}], indirect=True)
async def test_the_demo_saves_no_recording_consent_answer(
    client: httpx.AsyncClient, db: AsyncSession, api_settings: Settings
) -> None:
    app = await prepared(db, [CONSENT], adapter="ashby")
    before = api_settings.profile_path.read_bytes()

    resp = await patch(client, app, {"field_key": CONSENT.key, "value": CONSENT.options[1]})

    assert resp.status_code == 200
    assert api_settings.profile_path.read_bytes() == before
