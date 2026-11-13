import uuid
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from teky.config import Settings
from teky.db.models import Application, Contact, OAuthCredential, OutreachDraft
from teky.domain.applications import ApplicationStatus
from teky.domain.enums import ContactKind, EmailStatus, ReviewStatus
from teky.ingest.gmail import SCOPES
from teky.llm.fake import FakeLLM
from teky.network.drafting import DraftResult, Writing, write_outreach
from teky.services.outreach import drafting
from tests.factories import events_for, make_application, make_job, reviews_for
from tests.resume.canned import FIXTURES, MASTER

pytestmark = pytest.mark.db

BODY = (
    "Hi Ada,\n\nI applied for the Backend Engineer role at Acme. At Cobalt Labs I built a "
    "rate-limiting service in Go backed by Redis that cut noisy-neighbor incidents by 70%.\n\n"
    "Would you be open to a short call?\n\nThanks,\nJordan"
)
PREFERENCES = """\
titles: [Engineer]
timezone: America/New_York
daily_caps: {outreach_per_day: 3}
"""


@pytest.fixture
def api_settings(settings: Settings, tmp_path: Path) -> Settings:
    prefs = tmp_path / "preferences.yaml"
    prefs.write_text(PREFERENCES)
    return settings.model_copy(
        update={
            "resume_path": MASTER,
            "profile_path": FIXTURES / "profile.yaml",
            "preferences_path": prefs,
        }
    )


async def contact(
    db: AsyncSession, *, email: str | None = "ada@acme.dev", company: str = "Acme"
) -> tuple[Application, Contact]:
    job = await make_job(db, company=company)
    app = await make_application(db, job, ApplicationStatus.TAILORED)
    person = Contact(
        company_id=job.company_id,
        full_name="Ada Lovelace",
        title="Technical Recruiter",
        kind=ContactKind.RECRUITER,
        email=email,
        email_status=EmailStatus.LIKELY,
        source="manual",
        confidence=0.9,
        linkedin_url="https://www.linkedin.com/in/ada-lovelace",
    )
    db.add(person)
    await db.flush()
    return app, person


async def draft(
    client: httpx.AsyncClient,
    llm: FakeLLM,
    db: AsyncSession,
    kind: str = "recruiter_email",
    company: str = "Acme",
) -> dict[str, object]:
    app, person = await contact(db, company=company)
    subject = None if kind.startswith("linkedin") else "Backend Engineer application"
    llm.add(Writing, Writing(subject=subject, body=BODY, fact_ids=["exp.cobalt.1"]))
    resp = await client.post(
        f"/api/applications/{app.id}/outreach/draft",
        json={"contact_id": str(person.id), "kind": kind},
    )
    assert resp.status_code == 201, resp.text
    body: dict[str, object] = resp.json()
    return body


async def connect_gmail(db: AsyncSession, scopes: tuple[str, ...] = SCOPES) -> None:
    db.add(OAuthCredential(provider="gmail", encrypted_token=b"sealed", scopes=list(scopes)))
    await db.flush()


async def pending_item(client: httpx.AsyncClient, draft_id: object) -> str:
    resp = await client.get("/api/review-items", params={"subject_id": str(draft_id)})
    [item] = resp.json()["items"]
    return str(item["id"])


async def test_drafting_puts_the_draft_up_for_review(
    client: httpx.AsyncClient, llm: FakeLLM, db: AsyncSession
) -> None:
    out = await draft(client, llm, db)

    assert out["status"] == "pending_review"
    assert out["kind"] == "recruiter_email"
    assert out["channel"] == "email"
    assert (out["fact_ids"], out["violations"]) == (["exp.cobalt.1"], [])
    assert out["recipient"]["full_name"] == "Ada Lovelace"  # type: ignore[index]
    await pending_item(client, out["id"])


async def test_drafting_needs_an_address_for_email(
    client: httpx.AsyncClient, db: AsyncSession
) -> None:
    app, person = await contact(db, email=None)
    resp = await client.post(
        f"/api/applications/{app.id}/outreach/draft",
        json={"contact_id": str(person.id), "kind": "recruiter_email"},
    )
    assert resp.status_code == 409
    assert resp.json()["code"] == "cannot_draft"


async def test_drafting_for_a_missing_contact(client: httpx.AsyncClient, db: AsyncSession) -> None:
    app, _ = await contact(db)
    resp = await client.post(
        f"/api/applications/{app.id}/outreach/draft",
        json={"contact_id": str(app.id), "kind": "recruiter_email"},
    )
    assert resp.status_code == 404


async def test_an_edit_is_checked_again(
    client: httpx.AsyncClient, llm: FakeLLM, db: AsyncSession
) -> None:
    out = await draft(client, llm, db)

    resp = await client.patch(
        f"/api/outreach-drafts/{out['id']}",
        json={"body": BODY.replace("Cobalt Labs", "Google"), "subject": "Hello"},
    )

    assert resp.status_code == 200
    edited = resp.json()
    assert edited["subject"] == "Hello"
    assert edited["violations"] == ["names not in the resume: Google"]
    item = (await client.get(f"/api/review-items/{await pending_item(client, out['id'])}")).json()
    assert item["reason"] == "check before sending: names not in the resume: Google"
    assert "edited" in [e.kind for e in await events_for(db, edited["id"])]


async def test_approving_an_email_without_the_send_scope_is_refused(
    client: httpx.AsyncClient, llm: FakeLLM, db: AsyncSession
) -> None:
    await connect_gmail(db, scopes=SCOPES[:1])
    out = await draft(client, llm, db)
    item_id = await pending_item(client, out["id"])

    resp = await client.post(f"/api/review-items/{item_id}/approve")

    assert resp.status_code == 409
    assert resp.json()["code"] == "gmail_send_blocked"
    assert "from Settings in the dashboard" in resp.json()["detail"]
    assert len(await reviews_for(db, out["id"], ReviewStatus.PENDING)) == 1  # type: ignore[arg-type]
    thread = (await client.get(f"/api/outreach-drafts/{out['id']}/thread")).json()
    assert "from Settings in the dashboard" in thread["send_blocker"]


async def test_approving_an_email_schedules_it(
    client: httpx.AsyncClient, llm: FakeLLM, db: AsyncSession
) -> None:
    await connect_gmail(db)
    out = await draft(client, llm, db)

    resp = await client.post(f"/api/review-items/{await pending_item(client, out['id'])}/approve")

    assert resp.status_code == 200, resp.text
    assert resp.json()["subject"]["status"] == "scheduled"
    scheduled = (await client.get(f"/api/outreach-drafts/{out['id']}")).json()
    assert scheduled["status"] == "scheduled"
    assert scheduled["scheduled_for"] is not None
    thread = (await client.get(f"/api/outreach-drafts/{out['id']}/thread")).json()
    assert thread == {
        "draft_id": out["id"],
        "status": "scheduled",
        "gmail_thread_id": None,
        "sent_at": None,
        "replied_at": None,
        "bounced_at": None,
        "thread_checked_at": None,
        "follow_up": None,
        "send_blocker": None,
    }
    patch = await client.patch(f"/api/outreach-drafts/{out['id']}", json={"body": "changed"})
    assert patch.status_code == 409
    assert patch.json()["code"] == "draft_locked"


async def test_a_subject_with_a_line_break_is_refused(
    client: httpx.AsyncClient, llm: FakeLLM, db: AsyncSession
) -> None:
    out = await draft(client, llm, db)

    resp = await client.patch(
        f"/api/outreach-drafts/{out['id']}", json={"subject": "Hi\r\nBcc: eve@example.test"}
    )

    assert resp.status_code == 422


async def test_an_email_with_warnings_needs_them_acknowledged(
    client: httpx.AsyncClient, llm: FakeLLM, db: AsyncSession
) -> None:
    await connect_gmail(db)
    out = await draft(client, llm, db)
    await client.patch(
        f"/api/outreach-drafts/{out['id']}", json={"body": BODY.replace("Cobalt Labs", "Google")}
    )
    item_id = await pending_item(client, out["id"])

    refused = await client.post(f"/api/review-items/{item_id}/approve")
    assert refused.status_code == 409
    assert refused.json()["code"] == "unacknowledged_warnings"
    assert refused.json()["warnings"] == ["names not in the resume: Google"]
    assert len(await reviews_for(db, out["id"], ReviewStatus.PENDING)) == 1  # type: ignore[arg-type]

    resp = await client.post(
        f"/api/review-items/{item_id}/approve", json={"acknowledge_warnings": True}
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["subject"]["status"] == "scheduled"


async def test_a_shaky_guessed_address_needs_acknowledging(
    client: httpx.AsyncClient, llm: FakeLLM, db: AsyncSession
) -> None:
    await connect_gmail(db)
    out = await draft(client, llm, db)
    person = await db.get_one(Contact, uuid.UUID(str(out["contact_id"])))
    person.email_status, person.email_confidence = EmailStatus.UNVERIFIED, 0.24
    await db.flush()

    resp = await client.post(f"/api/review-items/{await pending_item(client, out['id'])}/approve")

    assert resp.status_code == 409
    assert "unverified guess" in resp.json()["detail"]


async def test_an_address_changed_since_drafting_has_to_be_reviewed(
    client: httpx.AsyncClient, llm: FakeLLM, db: AsyncSession
) -> None:
    await connect_gmail(db)
    out = await draft(client, llm, db)
    assert out["to_email"] == "ada@acme.dev"
    person = await db.get_one(Contact, uuid.UUID(str(out["contact_id"])))
    person.email = "ada.lovelace@acme.dev"
    await db.flush()
    item_id = await pending_item(client, out["id"])

    refused = await client.post(f"/api/review-items/{item_id}/approve")
    assert refused.status_code == 409
    assert "address changed" in refused.json()["detail"]

    saved = await client.patch(f"/api/outreach-drafts/{out['id']}", json={"body": BODY})
    assert saved.json()["to_email"] == "ada.lovelace@acme.dev"
    assert (await client.post(f"/api/review-items/{item_id}/approve")).status_code == 200


async def test_approving_a_linkedin_note_needs_no_gmail(
    client: httpx.AsyncClient, llm: FakeLLM, db: AsyncSession
) -> None:
    out = await draft(client, llm, db, kind="linkedin_message")

    resp = await client.post(f"/api/review-items/{await pending_item(client, out['id'])}/approve")

    assert resp.status_code == 200
    assert resp.json()["subject"]["status"] == "approved"


async def test_drafts_can_be_listed_for_one_application(
    client: httpx.AsyncClient, llm: FakeLLM, db: AsyncSession
) -> None:
    out = await draft(client, llm, db)
    # The body names Acme, so the Globex draft is retried once before it goes to review.
    llm.add(Writing, Writing(subject="Hi", body=BODY, fact_ids=["exp.cobalt.1"]))
    await draft(client, llm, db, company="Globex")

    resp = await client.get(
        "/api/outreach-drafts", params={"application_id": out["application_id"]}
    )

    [only] = resp.json()["items"]
    assert only["id"] == out["id"]
    assert only["recipient"]["email_status"] == "likely"


async def test_the_contact_is_checked_again_after_the_model_writes(
    client: httpx.AsyncClient, llm: FakeLLM, db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, person = await contact(db)
    llm.add(Writing, Writing(subject="Hi", body=BODY, fact_ids=["exp.cobalt.1"]))

    async def bounced_meanwhile(*args: Any, **kwargs: Any) -> DraftResult:
        # No transaction of the request's is open now, so this doesn't wait on a lock.
        await db.execute(
            update(Contact).where(Contact.id == person.id).values(email_status=EmailStatus.INVALID)
        )
        return await write_outreach(*args, **kwargs)

    monkeypatch.setattr(drafting, "write_outreach", bounced_meanwhile)
    resp = await client.post(
        f"/api/applications/{app.id}/outreach/draft",
        json={"contact_id": str(person.id), "kind": "recruiter_email"},
    )

    assert resp.status_code == 409
    assert "invalid" in resp.json()["detail"]
    assert await db.scalar(select(func.count()).select_from(OutreachDraft)) == 0
