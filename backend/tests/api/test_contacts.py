import uuid

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from teky.db.models import Contact
from teky.domain.enums import ContactKind, EmailStatus
from teky.services.jobs import upsert_company
from tests.factories import events_for, make_application, make_job
from tests.fakes import FakeQueue

pytestmark = pytest.mark.db


async def add_contact(
    db: AsyncSession, company_id: uuid.UUID, name: str, **fields: object
) -> Contact:
    contact = Contact(
        company_id=company_id, full_name=name, source="team_page", confidence=0.8, **fields
    )
    db.add(contact)
    await db.flush()
    return contact


async def test_discover_is_queued_once(
    client: httpx.AsyncClient, db: AsyncSession, queue: FakeQueue
) -> None:
    company = await upsert_company(db, "Acme")
    app = await make_application(db, await make_job(db, company="Acme"))
    url = f"/api/companies/{company.id}/contacts/discover"

    resp = await client.post(url, json={"application_id": str(app.id)})
    assert resp.status_code == 202
    assert resp.json() == {"company_id": str(company.id), "queued": True}
    assert queue.jobs == {
        f"contacts:{company.id}": ("discover_contacts", (str(company.id), str(app.id)))
    }
    assert (await client.post(url)).json()["queued"] is False


async def test_discover_needs_a_known_company_and_application(
    client: httpx.AsyncClient, db: AsyncSession, queue: FakeQueue
) -> None:
    assert (
        await client.post(f"/api/companies/{uuid.uuid4()}/contacts/discover")
    ).status_code == 404
    company = await upsert_company(db, "Acme")
    resp = await client.post(
        f"/api/companies/{company.id}/contacts/discover", json={"application_id": str(uuid.uuid4())}
    )
    assert resp.status_code == 404
    assert queue.jobs == {}


async def test_contacts_are_listed_best_first_for_the_application(
    client: httpx.AsyncClient, db: AsyncSession
) -> None:
    company = await upsert_company(db, "Acme")
    app = await make_application(
        db, await make_job(db, "Backend Engineer, Billing", company="Acme")
    )
    await add_contact(
        db, company.id, "Eve Engineer", kind=ContactKind.ENGINEER, title="Engineer, Billing"
    )
    await add_contact(
        db,
        company.id,
        "Mo Manager",
        kind=ContactKind.HIRING_MANAGER,
        title="Engineering Manager, Search",
    )
    await add_contact(
        db, company.id, "Ria Recruiter", kind=ContactKind.RECRUITER, title="Recruiter"
    )

    resp = await client.get(
        f"/api/companies/{company.id}/contacts", params={"application_id": str(app.id)}
    )
    assert resp.status_code == 200
    assert [(c["full_name"], c["rank_reason"]) for c in resp.json()] == [
        ("Ria Recruiter", "recruiter"),
        ("Eve Engineer", "engineer on the team"),
        ("Mo Manager", "hiring manager"),
    ]


async def test_the_user_corrects_a_contact(client: httpx.AsyncClient, db: AsyncSession) -> None:
    company = await upsert_company(db, "Acme")
    contact = await add_contact(
        db,
        company.id,
        "Jane Doe",
        email="jane.doe@acme.example",
        email_status=EmailStatus.UNVERIFIED,
        email_confidence=0.3,
    )

    resp = await client.patch(
        f"/api/contacts/{contact.id}",
        json={
            "email": " JDoe@Acme.example ",
            "kind": "hiring_manager",
            "title": "CTO",
            "kind_x": 1,
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["email"] == "jdoe@acme.example"
    assert (body["email_status"], body["email_confidence"]) == ("verified", 1.0)
    assert (body["kind"], body["title"]) == ("hiring_manager", "CTO")
    assert body["edited_at"] is not None
    assert (await client.get(f"/api/contacts/{contact.id}")).json() == body
    [event] = await events_for(db, contact.id)
    assert event.payload == {"fields": ["email", "email_status", "kind", "title"]}


async def test_the_user_marks_and_unmarks_an_alum(
    client: httpx.AsyncClient, db: AsyncSession
) -> None:
    company = await upsert_company(db, "Acme")
    contact = await add_contact(db, company.id, "Jane Doe")
    url = f"/api/contacts/{contact.id}"
    assert (await client.patch(url, json={"alumni": True})).json()["alumni"] is True
    assert (await client.patch(url, json={"alumni": None})).json()["alumni"] is True
    assert (await client.patch(url, json={"alumni": False})).json()["alumni"] is False


async def test_patch_validates(client: httpx.AsyncClient, db: AsyncSession) -> None:
    company = await upsert_company(db, "Acme")
    contact = await add_contact(db, company.id, "Jane Doe")
    url = f"/api/contacts/{contact.id}"
    assert (await client.patch(url, json={"email": "not an email"})).status_code == 422
    assert (await client.patch(url, json={"kind": "boss"})).status_code == 422
    # A null for something that can't be empty changes nothing.
    resp = await client.patch(url, json={"kind": None, "notes": "met at career fair"})
    assert (resp.json()["kind"], resp.json()["notes"]) == ("other", "met at career fair")
    assert (await client.patch(f"/api/contacts/{uuid.uuid4()}", json={})).status_code == 404


async def test_renaming_into_an_existing_contact_conflicts(
    client: httpx.AsyncClient, db: AsyncSession
) -> None:
    company = await upsert_company(db, "Acme")
    await add_contact(db, company.id, "Jane Doe")
    other = await add_contact(db, company.id, "J. Doe")
    resp = await client.patch(f"/api/contacts/{other.id}", json={"full_name": "Jane A. Doe"})
    assert resp.status_code == 409


async def test_the_user_moves_and_clears_a_check_in(
    client: httpx.AsyncClient, db: AsyncSession
) -> None:
    company = await upsert_company(db, "Acme")
    contact = await add_contact(db, company.id, "Jane Doe")
    url = f"/api/contacts/{contact.id}"

    body = (await client.patch(url, json={"check_in_on": "2027-03-01"})).json()
    assert (body["check_in_on"], body["check_in_note"]) == ("2027-03-01", None)
    # Not a correction of who they are, so the next email from them can still fill them in.
    assert body["edited_at"] is None
    body = (await client.patch(url, json={"check_in_on": None})).json()
    assert body["check_in_on"] is None
