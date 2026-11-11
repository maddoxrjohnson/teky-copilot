from teky.db.models import Contact, OutreachDraft
from teky.domain.enums import EmailStatus

# Below this, an address nobody could verify is a guess the reviewer has to accept knowingly.
_SHAKY_CONFIDENCE = 0.5


def _same_address(a: str | None, b: str | None) -> bool:
    return a is not None and b is not None and a.casefold() == b.casefold()


def address_problem(draft: OutreachDraft, contact: Contact) -> str | None:
    if not draft.to_email:
        return f"the draft to {contact.full_name} has no address"
    if not _same_address(contact.email, draft.to_email):
        return f"{contact.full_name}'s address changed from {draft.to_email} after review"
    if contact.email_status is EmailStatus.INVALID:
        return f"{draft.to_email} is marked invalid (it bounced or failed a check)"
    return None


def approval_warnings(draft: OutreachDraft, contact: Contact) -> list[str]:
    warnings = list(draft.violations)
    shaky = (contact.email_confidence or 0.0) < _SHAKY_CONFIDENCE
    if contact.email_status is EmailStatus.UNVERIFIED and shaky:
        warnings.append(f"{draft.to_email} is an unverified guess at the address")
    return warnings
