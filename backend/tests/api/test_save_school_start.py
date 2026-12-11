import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from teky.apply.form import FormField
from teky.apply.profile import load_profile
from teky.apply.sheet import Answer, Source, Unanswered
from teky.config import REPO_ROOT, Settings
from teky.db.models import Application, PreparedForm
from teky.domain.applications import ApplicationStatus
from teky.resume.models import Contact, Education, MasterResume, load_master
from teky.services.workflow import transition_application
from teky.storage.yaml_files import write_yaml
from tests.clients import client_with
from tests.factories import make_application

pytestmark = pytest.mark.db

LAKESHORE = "Lakeshore Polytechnic"
MONTHS = ["January", "February", "March", "August", "September"]
SCHOOL = FormField(key="#school--0", label="School", kind="text")
MONTH = FormField(key="#start-month--0", label="Start date month", kind="select", options=MONTHS)
YEAR = FormField(key="#start-year--0", label="Start date year", kind="text")
END_YEAR = FormField(key="#end-year--0", label="End date year", kind="text")
SECOND_SCHOOL = FormField(key="#school--1", label="School", kind="text")
SECOND_MONTH = FormField(
    key="#start-month--1", label="Start date month", kind="select", options=MONTHS
)
SECOND_YEAR = FormField(key="#start-year--1", label="Start date year", kind="text")
FIELDS = [SCHOOL, MONTH, YEAR, END_YEAR, SECOND_MONTH]


def entry(number: int, label: str) -> FormField:
    return FormField(
        key=f"#edu{number}-{label}", label=label, kind="text", section=f"Education {number}"
    )


def school(name: str = LAKESHORE, **dates: str) -> Education:
    return Education(school=name, degree="B.S. in Geology", end="May 2027", **dates)


def write_master(path: Path, *education: Education) -> None:
    contact = Contact(name="Pat Example", email="pat@example.com")
    write_yaml(path, MasterResume(contact=contact, education=list(education)))


@pytest.fixture
def api_settings(settings: Settings, tmp_path: Path) -> Settings:
    profile_path = tmp_path / "profile.yaml"
    profile = load_profile(REPO_ROOT / "profile.example.yaml")
    write_yaml(profile_path, profile.model_copy(update={"education": None}))
    resume_path = tmp_path / "master.yaml"
    write_master(resume_path, school())
    return settings.model_copy(
        update={"profile_path": profile_path, "resume_path": resume_path, "demo": False}
    )


def said(key: str, value: str, source: Source = "profile") -> Answer:
    return Answer(field_key=key, value=value, source=source, confidence=1.0)


async def prepared(
    db: AsyncSession,
    fields: list[FormField] = FIELDS,
    answers: list[Answer] | None = None,
) -> Application:
    app = await make_application(db, status=ApplicationStatus.TAILORED)
    await transition_application(db, app, ApplicationStatus.PENDING_REVIEW)
    given = [said(SCHOOL.key, LAKESHORE)] if answers is None else answers
    keys = {a.field_key for a in given}
    db.add(
        PreparedForm(
            application_id=app.id,
            resume_version_id=app.resume_version_id,
            adapter="greenhouse",
            form_url="https://boards.greenhouse.io/acme/jobs/1",
            fields=[f.model_dump(mode="json") for f in fields],
            answers=[a.model_dump(mode="json") for a in given],
            unanswered=[
                Unanswered(field_key=f.key, reason="nothing on record").model_dump()
                for f in fields
                if f.key not in keys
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


def saved(key: str, value: str) -> dict[str, Any]:
    return {"field_key": key, "value": value, "save_to_records": True}


def typed(key: str, value: str) -> dict[str, Any]:
    return {"field_key": key, "value": value}


def form_start(settings: Settings, number: int = 1) -> str | None:
    return load_master(settings.resume_path).education[number - 1].form_start


async def flags(client: httpx.AsyncClient, app: Application) -> dict[str, bool]:
    resp = await client.get(f"/api/applications/{app.id}/prepared")
    return {f["key"]: f["savable_to_records"] for f in resp.json()["fields"]}


async def test_only_a_schools_missing_start_can_be_saved_to_his_records(
    client: httpx.AsyncClient, db: AsyncSession, api_settings: Settings
) -> None:
    app = await prepared(db)

    # The second school isn't on the resume, and an end date isn't a start.
    assert await flags(client, app) == {
        SCHOOL.key: False,
        MONTH.key: True,
        YEAR.key: True,
        END_YEAR.key: False,
        SECOND_MONTH.key: False,
    }

    write_master(api_settings.resume_path, school(start="Aug 2021"))
    assert not any((await flags(client, app)).values())


async def test_a_start_month_and_year_are_saved_once_both_are_answered(
    client: httpx.AsyncClient, db: AsyncSession, api_settings: Settings
) -> None:
    app = await prepared(db)

    resp = await patch(client, app, saved(MONTH.key, "August"))
    assert resp.status_code == 200
    assert resp.json()["to_records"] == [
        {"field_key": MONTH.key, "saved": False, "waiting_on": "year"}
    ]
    assert form_start(api_settings) is None

    resp = await patch(client, app, saved(YEAR.key, "2023"))
    assert resp.status_code == 200
    assert form_start(api_settings) == "Aug 2023"
    assert load_master(api_settings.resume_path).education[0].start is None
    out = resp.json()
    assert {r["field_key"]: r["saved"] for r in out["to_records"]} == {
        MONTH.key: True,
        YEAR.key: True,
    }
    savable = {f["key"]: f["savable_to_records"] for f in out["fields"]}
    assert not savable[MONTH.key]
    assert not savable[YEAR.key]


async def test_a_ticked_month_saves_with_a_year_typed_later_without_the_tick(
    client: httpx.AsyncClient, db: AsyncSession, api_settings: Settings
) -> None:
    app = await prepared(db)
    await patch(client, app, saved(MONTH.key, "August"))
    assert form_start(api_settings) is None

    resp = await patch(client, app, typed(YEAR.key, "2023"))

    assert resp.status_code == 200
    assert form_start(api_settings) == "Aug 2023"
    assert resp.json()["to_records"] == [
        {"field_key": MONTH.key, "saved": True, "waiting_on": None}
    ]


async def test_a_year_typed_without_the_tick_pairs_with_a_saved_month(
    client: httpx.AsyncClient, db: AsyncSession, api_settings: Settings
) -> None:
    app = await prepared(db)
    await patch(client, app, typed(YEAR.key, "2022"))
    assert form_start(api_settings) is None

    resp = await patch(client, app, saved(MONTH.key, "September"))

    assert resp.status_code == 200
    assert form_start(api_settings) == "Sep 2022"


async def test_a_drafted_year_never_completes_a_saved_month(
    client: httpx.AsyncClient, db: AsyncSession, api_settings: Settings
) -> None:
    app = await prepared(db, answers=[said(SCHOOL.key, LAKESHORE), said(YEAR.key, "2023", "llm")])

    resp = await patch(client, app, saved(MONTH.key, "August"))

    assert resp.status_code == 200
    assert form_start(api_settings) is None
    assert resp.json()["to_records"][0]["waiting_on"] == "year"


async def test_another_schools_year_never_completes_a_saved_month(
    client: httpx.AsyncClient, db: AsyncSession, api_settings: Settings
) -> None:
    write_master(api_settings.resume_path, school(), school("Harbor Point College"))
    fields = [SCHOOL, MONTH, YEAR, SECOND_SCHOOL, SECOND_MONTH, SECOND_YEAR]
    answers = [said(SCHOOL.key, LAKESHORE), said(SECOND_SCHOOL.key, "Harbor Point College")]
    app = await prepared(db, fields, answers)
    await patch(client, app, typed(SECOND_YEAR.key, "2019"))

    resp = await patch(client, app, saved(MONTH.key, "August"))

    assert resp.status_code == 200
    assert form_start(api_settings, 1) is None
    assert form_start(api_settings, 2) is None


async def test_a_start_is_never_saved_to_a_school_the_form_doesnt_name(
    client: httpx.AsyncClient, db: AsyncSession, api_settings: Settings
) -> None:
    app = await prepared(db)
    # A school added at the top since the form was prepared: entry 1 is now another school.
    write_master(api_settings.resume_path, school("Harbor Point College"), school())
    before = api_settings.resume_path.read_bytes()

    assert not (await flags(client, app))[MONTH.key]
    resp = await patch(client, app, saved(MONTH.key, "August"), saved(YEAR.key, "2023"))

    assert resp.status_code == 422
    assert resp.json()["code"] == "invalid_answer"
    assert api_settings.resume_path.read_bytes() == before

    unnamed = await prepared(db, answers=[])
    assert not (await flags(client, unnamed))[MONTH.key]


async def test_a_start_stored_ticked_isnt_saved_once_the_school_box_names_another(
    client: httpx.AsyncClient, db: AsyncSession, api_settings: Settings
) -> None:
    app = await prepared(db)
    await patch(client, app, saved(MONTH.key, "August"))
    await patch(client, app, typed(SCHOOL.key, "Harbor Point College"))

    resp = await patch(client, app, typed(YEAR.key, "2023"))

    assert resp.status_code == 200
    assert form_start(api_settings) is None
    assert resp.json()["to_records"] == [
        {"field_key": MONTH.key, "saved": False, "waiting_on": None}
    ]


async def test_a_full_start_date_is_saved_at_once(
    client: httpx.AsyncClient, db: AsyncSession, api_settings: Settings
) -> None:
    name, start = entry(1, "School or University"), entry(1, "From")
    app = await prepared(db, [name, start], [said(name.key, LAKESHORE)])

    resp = await patch(client, app, saved(start.key, "2023-08"))

    assert resp.status_code == 200
    assert form_start(api_settings) == "Aug 2023"


async def test_a_year_only_box_isnt_offered_and_saves_nothing(
    client: httpx.AsyncClient, db: AsyncSession, api_settings: Settings
) -> None:
    name, first_year = entry(1, "School or University"), entry(1, "First Year Attended")
    app = await prepared(db, [name, first_year], [said(name.key, LAKESHORE)])
    before = api_settings.resume_path.read_bytes()

    assert not (await flags(client, app))[first_year.key]
    resp = await patch(client, app, saved(first_year.key, "2023"))

    assert resp.status_code == 422
    assert api_settings.resume_path.read_bytes() == before


async def test_an_entry_numbered_0_is_no_school_on_record(
    client: httpx.AsyncClient, db: AsyncSession, api_settings: Settings
) -> None:
    name, start = entry(0, "School or University"), entry(0, "From")
    app = await prepared(db, [name, start], [said(name.key, LAKESHORE)])

    assert not (await flags(client, app))[start.key]


async def test_a_start_on_record_is_never_overwritten(
    client: httpx.AsyncClient, db: AsyncSession, api_settings: Settings
) -> None:
    write_master(api_settings.resume_path, school(form_start="Jan 2020"))
    before = api_settings.resume_path.read_bytes()
    name, start = entry(1, "School or University"), entry(1, "From")
    app = await prepared(db, [name, start], [said(name.key, LAKESHORE)])

    resp = await patch(client, app, saved(start.key, "2023-08"))

    assert resp.status_code == 200
    assert api_settings.resume_path.read_bytes() == before
    assert resp.json()["to_records"] == [
        {"field_key": start.key, "saved": False, "waiting_on": None}
    ]


async def test_only_a_schools_start_can_be_saved_to_his_records(
    client: httpx.AsyncClient, db: AsyncSession, api_settings: Settings
) -> None:
    before = api_settings.resume_path.read_bytes()
    app = await prepared(db)

    resp = await patch(client, app, saved(END_YEAR.key, "2027"))

    assert resp.status_code == 422
    assert resp.json()["code"] == "invalid_answer"
    assert api_settings.resume_path.read_bytes() == before


async def test_the_demo_saves_nothing_to_his_records(api_settings: Settings) -> None:
    before = api_settings.resume_path.read_bytes()
    async with client_with(api_settings.model_copy(update={"demo": True})) as c:
        resp = await c.patch(
            f"/api/applications/{uuid.uuid4()}/answers",
            json={"answers": [saved(MONTH.key, "August")]},
        )
    assert resp.status_code == 409
    assert api_settings.resume_path.read_bytes() == before
