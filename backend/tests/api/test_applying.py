import tempfile
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from teky.apply import windows_chrome
from teky.apply.adapters.base import CAPTCHA_AFTER_SUBMIT
from teky.apply.form import FormField
from teky.apply.sheet import Answer, FileRef, Unanswered
from teky.db.models import Application, PreparedForm
from teky.domain.applications import ApplicationStatus
from teky.domain.enums import ApplicationChannel, EntityType
from teky.services.applying import get_prepared
from teky.services.events import record_event
from teky.services.workflow import transition_application
from tests.factories import make_application
from tests.fakes import FakeQueue
from tests.services.form_fakes import FORM_URL, form

pytestmark = pytest.mark.db


async def prepared(
    db: AsyncSession,
    tmp_path: Path,
    status: ApplicationStatus = ApplicationStatus.PENDING_REVIEW,
    channel: ApplicationChannel = ApplicationChannel.ATS,
) -> Application:
    # Only a submit stops at a CAPTCHA.
    start = (
        ApplicationStatus.SUBMITTING
        if status is ApplicationStatus.CAPTCHA
        else ApplicationStatus.TAILORED
    )
    app = await make_application(db, status=start, channel=channel)
    if status is not start:
        await transition_application(db, app, status)
    shot = tmp_path / "prepared.png"
    shot.write_bytes(b"\x89PNG\r\n\x1a\nfake")
    answers = [
        Answer(field_key="#first_name", value="Jordan", source="profile", confidence=0.95),
        Answer(field_key="#email", value="j@example.com", source="profile", confidence=0.95),
        Answer(
            field_key="#resume",
            value=FileRef(kind="resume", path=tmp_path / "resume.pdf"),
            source="resume",
            confidence=0.95,
        ),
    ]
    db.add(
        PreparedForm(
            application_id=app.id,
            resume_version_id=app.resume_version_id,
            adapter="greenhouse",
            form_url=FORM_URL,
            fields=[f.model_dump(mode="json") for f in form()],
            answers=[a.model_dump(mode="json") for a in answers],
            unanswered=[
                Unanswered(field_key=k, reason="no rule or saved answer fits").model_dump()
                for k in ("#authorized", "#heard")
            ],
            blockers=[],
            fill_report=[],
            screenshot_path=str(shot),
            prepared_at=datetime.now(UTC),
        )
    )
    await db.flush()
    return app


async def test_the_prepared_form_shows_fields_answers_and_gaps(
    client: httpx.AsyncClient, db: AsyncSession, tmp_path: Path
) -> None:
    app = await prepared(db, tmp_path)

    resp = await client.get(f"/api/applications/{app.id}/prepared")

    assert resp.status_code == 200
    body = resp.json()
    assert body["adapter"] == "greenhouse"
    assert body["form_url"] == FORM_URL
    assert [f["key"] for f in body["fields"]] == [f.key for f in form()]
    assert body["fields"][3]["options"] == ["Yes", "No"]
    assert body["answers"][0] == {
        "field_key": "#first_name",
        "value": "Jordan",
        "source": "profile",
        "confidence": 0.95,
        "rationale": "",
        "aliases": [],
        "exact_name": False,
        "only_among": [],
        "sole_row": False,
        "reused": None,
        "to_records": False,
    }
    assert body["answers"][2]["value"] == {
        "kind": "resume",
        "path": str(tmp_path / "resume.pdf"),
        "text": None,
    }
    assert body["missing_required"] == ["#authorized"]
    assert body["has_screenshot"] is True
    assert body["has_final_screenshot"] is False


async def test_no_prepared_form_is_a_404(client: httpx.AsyncClient, db: AsyncSession) -> None:
    app = await make_application(db, status=ApplicationStatus.TAILORED)
    resp = await client.get(f"/api/applications/{app.id}/prepared")
    assert resp.status_code == 404


async def test_answers_are_edited_before_approval(
    client: httpx.AsyncClient, db: AsyncSession, tmp_path: Path
) -> None:
    app = await prepared(db, tmp_path)

    resp = await client.patch(
        f"/api/applications/{app.id}/answers",
        json={"answers": [{"field_key": "#authorized", "value": "Yes"}]},
    )

    assert resp.status_code == 200
    body = resp.json()
    assert body["missing_required"] == []
    edited = next(a for a in body["answers"] if a["field_key"] == "#authorized")
    assert (edited["value"], edited["source"]) == ("Yes", "human")
    assert body["edited_at"] is not None
    assert [u["field_key"] for u in body["unanswered"]] == ["#heard"]


async def with_drafted_letter(db: AsyncSession, app: Application, upload: Path) -> None:
    form_row = await get_prepared(db, app.id)
    assert form_row is not None
    letter = Answer(
        field_key="#cover",
        value=FileRef(kind="cover_letter", path=upload, text="Dear team"),
        source="llm",
        confidence=0.6,
    )
    form_row.fields = [
        *form_row.fields,
        FormField(key="#cover", label="Cover Letter", kind="file", required=True).model_dump(
            mode="json"
        ),
    ]
    form_row.answers = [*form_row.answers, letter.model_dump(mode="json")]
    await db.flush()


async def test_clearing_a_drafted_cover_letter_removes_its_file(
    client: httpx.AsyncClient, db: AsyncSession, tmp_path: Path
) -> None:
    app = await prepared(db, tmp_path)
    upload = tmp_path / "Jordan Rivera Cover Letter.pdf"
    upload.write_bytes(b"%PDF-1.4")
    sidecar = tmp_path / "cover-letter.txt"
    sidecar.write_text("Dear team")
    await with_drafted_letter(db, app, upload)

    resp = await client.patch(
        f"/api/applications/{app.id}/answers",
        json={"answers": [{"field_key": "#cover", "value": None}]},
    )

    assert resp.status_code == 200
    body = resp.json()
    assert not upload.exists()
    assert sidecar.read_text() == "Dear team"
    assert all(a["field_key"] != "#cover" for a in body["answers"])
    gap = next(u for u in body["unanswered"] if u["field_key"] == "#cover")
    assert gap["reason"] == "cleared by a person"


async def test_a_cleared_cover_letter_survives_a_failed_commit(
    client: httpx.AsyncClient,
    db: AsyncSession,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = await prepared(db, tmp_path)
    upload = tmp_path / "Jordan Rivera Cover Letter.pdf"
    upload.write_bytes(b"%PDF-1.4")
    await with_drafted_letter(db, app, upload)

    async def failing_commit() -> None:
        raise RuntimeError("commit failed")

    monkeypatch.setattr(db, "commit", failing_commit)

    with pytest.raises(RuntimeError, match="commit failed"):
        await client.patch(
            f"/api/applications/{app.id}/answers",
            json={"answers": [{"field_key": "#cover", "value": None}]},
        )

    assert upload.exists()


async def test_clearing_a_cover_letter_outside_the_artifacts_folder_leaves_the_file(
    client: httpx.AsyncClient, db: AsyncSession, tmp_path: Path
) -> None:
    app = await prepared(db, tmp_path)
    with tempfile.TemporaryDirectory() as elsewhere:
        stray = Path(elsewhere) / "Jordan Rivera Cover Letter.pdf"
        stray.write_bytes(b"%PDF-1.4")
        await with_drafted_letter(db, app, stray)

        resp = await client.patch(
            f"/api/applications/{app.id}/answers",
            json={"answers": [{"field_key": "#cover", "value": None}]},
        )

        assert resp.status_code == 200
        assert stray.exists()


async def test_an_option_the_field_doesnt_have_is_refused(
    client: httpx.AsyncClient, db: AsyncSession, tmp_path: Path
) -> None:
    app = await prepared(db, tmp_path)

    resp = await client.patch(
        f"/api/applications/{app.id}/answers",
        json={"answers": [{"field_key": "#authorized", "value": "Maybe"}]},
    )

    assert resp.status_code == 422
    assert resp.json()["code"] == "invalid_answer"
    again = await client.get(f"/api/applications/{app.id}/prepared")
    assert again.json()["missing_required"] == ["#authorized"]


async def test_approved_answers_are_locked(
    client: httpx.AsyncClient, db: AsyncSession, tmp_path: Path
) -> None:
    app = await prepared(db, tmp_path)
    await transition_application(db, app, ApplicationStatus.APPROVED)

    resp = await client.patch(
        f"/api/applications/{app.id}/answers",
        json={"answers": [{"field_key": "#heard", "value": "Other"}]},
    )

    assert resp.status_code == 409
    assert resp.json()["code"] == "answers_locked"


async def test_screenshots_are_served_as_png(
    client: httpx.AsyncClient, db: AsyncSession, tmp_path: Path
) -> None:
    app = await prepared(db, tmp_path)

    shot = await client.get(f"/api/applications/{app.id}/screenshots/prepared")
    final = await client.get(f"/api/applications/{app.id}/screenshots/final")
    bogus = await client.get(f"/api/applications/{app.id}/screenshots/other")

    assert shot.status_code == 200
    assert shot.headers["content-type"] == "image/png"
    assert shot.content.startswith(b"\x89PNG")
    assert final.status_code == 404
    assert bogus.status_code == 422


async def test_prepare_is_queued_for_an_ats_application(
    client: httpx.AsyncClient, db: AsyncSession, queue: FakeQueue
) -> None:
    app = await make_application(db, status=ApplicationStatus.TAILORED)

    resp = await client.post(f"/api/applications/{app.id}/prepare")

    assert resp.status_code == 202
    assert resp.json() == {"application_id": str(app.id), "queued": True}
    assert queue.jobs == {f"prepare:{app.id}": ("prepare_application", (str(app.id),))}
    again = await client.post(f"/api/applications/{app.id}/prepare")
    assert again.json()["queued"] is False


@pytest.mark.parametrize(
    ("status", "channel"),
    [
        (ApplicationStatus.APPROVED, ApplicationChannel.ATS),
        (ApplicationStatus.TAILORED, ApplicationChannel.COPILOT),
    ],
)
async def test_prepare_is_refused_when_there_is_no_form_to_fill(
    client: httpx.AsyncClient,
    db: AsyncSession,
    queue: FakeQueue,
    status: ApplicationStatus,
    channel: ApplicationChannel,
) -> None:
    app = await make_application(db, status=status, channel=channel)

    resp = await client.post(f"/api/applications/{app.id}/prepare")

    assert resp.status_code == 409
    assert queue.jobs == {}


async def test_a_stuck_application_is_handed_over_in_a_window(
    client: httpx.AsyncClient,
    db: AsyncSession,
    queue: FakeQueue,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DISPLAY", ":0")
    app = await prepared(db, tmp_path, ApplicationStatus.NEEDS_HUMAN)

    resp = await client.post(f"/api/applications/{app.id}/handoff")

    assert resp.status_code == 202
    assert queue.jobs == {f"handoff:{app.id}": ("handoff_application", (str(app.id),))}


async def test_a_handoff_needs_a_stuck_prepared_form_and_a_screen(
    client: httpx.AsyncClient,
    db: AsyncSession,
    queue: FakeQueue,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DISPLAY", ":0")
    in_review = await prepared(db, tmp_path, ApplicationStatus.PENDING_REVIEW)
    unprepared = await make_application(db, status=ApplicationStatus.NEEDS_HUMAN)
    assert (await client.post(f"/api/applications/{in_review.id}/handoff")).status_code == 409
    assert (await client.post(f"/api/applications/{unprepared.id}/handoff")).status_code == 409

    monkeypatch.delenv("DISPLAY")
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    monkeypatch.setattr(windows_chrome, "available", lambda: False)
    stuck = await prepared(db, tmp_path, ApplicationStatus.NEEDS_HUMAN)
    resp = await client.post(f"/api/applications/{stuck.id}/handoff")
    assert resp.status_code == 409
    assert "window" in resp.json()["detail"]
    assert queue.jobs == {}


async def test_no_handoff_after_teky_clicked_submit(
    client: httpx.AsyncClient,
    db: AsyncSession,
    queue: FakeQueue,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DISPLAY", ":0")
    app = await prepared(db, tmp_path, ApplicationStatus.NEEDS_HUMAN)
    app.applied_at = datetime.now(UTC)
    await db.flush()

    resp = await client.post(f"/api/applications/{app.id}/handoff")

    assert resp.status_code == 409
    assert "submit was already clicked" in resp.json()["detail"]
    assert queue.jobs == {}


@pytest.mark.parametrize("stuck", [ApplicationStatus.NEEDS_HUMAN, ApplicationStatus.CAPTCHA])
@pytest.mark.parametrize(("form_held", "status"), [(True, 202), (False, 409)])
async def test_a_captcha_that_held_the_form_can_still_be_handed_over(
    client: httpx.AsyncClient,
    db: AsyncSession,
    queue: FakeQueue,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    stuck: ApplicationStatus,
    form_held: bool,
    status: int,
) -> None:
    monkeypatch.setenv("DISPLAY", ":0")
    app = await prepared(db, tmp_path, stuck)
    app.applied_at = datetime.now(UTC)
    record_event(
        db,
        EntityType.APPLICATION,
        app.id,
        "submit_unconfirmed",
        {"blocker": CAPTCHA_AFTER_SUBMIT, "form_held": form_held},
    )
    await db.flush()

    resp = await client.post(f"/api/applications/{app.id}/handoff")

    assert resp.status_code == status
    assert (f"handoff:{app.id}" in queue.jobs) is form_held


async def _approve(client: httpx.AsyncClient, app: Application) -> httpx.Response:
    items = await client.get("/api/review-items", params={"subject_id": str(app.id)})
    [item] = items.json()["items"]
    return await client.post(f"/api/review-items/{item['id']}/approve")


async def test_approving_an_ats_application_queues_its_submit(
    client: httpx.AsyncClient, db: AsyncSession, queue: FakeQueue, tmp_path: Path
) -> None:
    app = await prepared(db, tmp_path)

    resp = await _approve(client, app)

    assert resp.status_code == 200
    assert queue.jobs == {f"submit:{app.id}": ("submit_application", (str(app.id),))}
    fetched = await client.get(f"/api/applications/{app.id}")
    assert fetched.json()["status"] == "approved"
    assert fetched.json()["applied_at"] is None


async def test_approving_a_copilot_application_queues_nothing(
    client: httpx.AsyncClient, db: AsyncSession, queue: FakeQueue, tmp_path: Path
) -> None:
    app = await prepared(db, tmp_path, channel=ApplicationChannel.COPILOT)

    resp = await _approve(client, app)

    assert resp.status_code == 200
    assert queue.jobs == {}


async def test_review_items_summarize_the_prepared_form(
    client: httpx.AsyncClient, db: AsyncSession, tmp_path: Path
) -> None:
    app = await prepared(db, tmp_path)
    missing = (await client.get(f"/api/applications/{app.id}/prepared")).json()["missing_required"]

    [item] = (await client.get("/api/review-items", params={"subject_id": str(app.id)})).json()[
        "items"
    ]

    form_summary = item["subject"]["form"]
    assert form_summary["blockers"] == 0
    assert form_summary["missing_required"] == len(missing) > 0


async def test_review_items_count_the_answers_to_check(
    client: httpx.AsyncClient, db: AsyncSession, tmp_path: Path
) -> None:
    app = await prepared(db, tmp_path)
    form_row = await get_prepared(db, app.id)
    assert form_row is not None
    form_row.answers = [
        *form_row.answers,
        Answer(field_key="#heard", value="Other", source="llm", confidence=0.6).model_dump(
            mode="json"
        ),
        # What a person typed is never theirs to check again, however it scored.
        Answer(field_key="#authorized", value="Yes", source="human", confidence=0.5).model_dump(
            mode="json"
        ),
    ]
    await db.flush()

    [item] = (await client.get("/api/review-items", params={"subject_id": str(app.id)})).json()[
        "items"
    ]

    assert item["subject"]["form"]["to_check"] == 1


async def test_review_items_have_no_form_before_it_is_prepared(
    client: httpx.AsyncClient, db: AsyncSession
) -> None:
    app = await make_application(db, status=ApplicationStatus.TAILORED)
    await transition_application(db, app, ApplicationStatus.PENDING_REVIEW)

    [item] = (await client.get("/api/review-items", params={"subject_id": str(app.id)})).json()[
        "items"
    ]

    assert item["subject"]["form"] is None
