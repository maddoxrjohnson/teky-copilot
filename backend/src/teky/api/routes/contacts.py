import uuid
from datetime import UTC, datetime

from fastapi import APIRouter, status

from teky.api.deps import QueueDep, SessionDep
from teky.api.errors import get_or_404
from teky.api.schemas.contacts import (
    ContactOut,
    ContactPatch,
    DiscoverQueued,
    DiscoverRequest,
    RankedContact,
)
from teky.db.models import Application, Company, Contact
from teky.domain.contacts import contact_key
from teky.domain.enums import EmailStatus, EntityType
from teky.services.contacts import ranked_contacts
from teky.services.events import record_event
from teky.worker.queue import enqueue_discover_contacts

router = APIRouter(tags=["contacts"])


@router.post("/companies/{company_id}/contacts/discover", status_code=status.HTTP_202_ACCEPTED)
async def post_discover_contacts(
    session: SessionDep,
    queue: QueueDep,
    company_id: uuid.UUID,
    body: DiscoverRequest | None = None,
) -> DiscoverQueued:
    company = await get_or_404(session, Company, company_id)
    application_id = body.application_id if body else None
    if application_id is not None:
        await get_or_404(session, Application, application_id)
    queued = await enqueue_discover_contacts(queue, company.id, application_id)
    return DiscoverQueued(company_id=company.id, queued=queued)


@router.get("/companies/{company_id}/contacts")
async def list_company_contacts(
    session: SessionDep, company_id: uuid.UUID, application_id: uuid.UUID | None = None
) -> list[RankedContact]:
    """Best first: recruiters, then the application's team, then alumni."""
    await get_or_404(session, Company, company_id)
    ranked = await ranked_contacts(session, company_id, application_id)
    return [
        RankedContact.model_validate(
            ContactOut.model_validate(c).model_dump() | {"rank": t.rank, "rank_reason": t.reason}
        )
        for c, t in ranked
    ]


@router.get("/contacts/{contact_id}")
async def get_contact(session: SessionDep, contact_id: uuid.UUID) -> ContactOut:
    return ContactOut.model_validate(await get_or_404(session, Contact, contact_id))


@router.patch("/contacts/{contact_id}")
async def patch_contact(
    session: SessionDep, contact_id: uuid.UUID, body: ContactPatch
) -> ContactOut:
    contact = await get_or_404(session, Contact, contact_id)
    changes = body.model_dump(exclude_unset=True)
    # These can't be cleared, so an explicit null leaves them as they are.
    for name in ("full_name", "kind", "alumni", "email_status"):
        if name in changes and changes[name] is None:
            del changes[name]
    if "full_name" in changes:
        contact.normalized_name = contact_key(changes["full_name"])
    if "email" in changes:
        email = changes["email"] = changes["email"].lower() if changes["email"] else None
        changes.setdefault(
            "email_status", EmailStatus.VERIFIED if email else EmailStatus.UNVERIFIED
        )
        contact.email_confidence = 1.0 if email else None
    for name, value in changes.items():
        setattr(contact, name, value)
    # Moving a check-in isn't correcting who they are, so later emails can still fill them in.
    if set(changes) - {"check_in_on", "check_in_note"}:
        contact.edited_at = datetime.now(UTC)
    if changes:
        record_event(session, EntityType.CONTACT, contact.id, "edited", {"fields": sorted(changes)})
    await session.flush()
    await session.refresh(contact)
    return ContactOut.model_validate(contact)
