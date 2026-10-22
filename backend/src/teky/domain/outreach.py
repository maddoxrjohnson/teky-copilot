from enum import StrEnum

from teky.domain.enums import OutreachChannel
from teky.domain.state import StateMachine


class OutreachStatus(StrEnum):
    DRAFT = "draft"
    PENDING_REVIEW = "pending_review"
    APPROVED = "approved"
    SCHEDULED = "scheduled"
    # Claimed by a worker that is about to call Gmail; never picked up again from here.
    SENDING = "sending"
    SENT = "sent"
    REPLIED = "replied"
    BOUNCED = "bounced"
    REJECTED = "rejected"
    # Withdrawn by Teky, e.g. a follow-up whose thread got a reply first.
    CANCELLED = "cancelled"
    # Sending broke partway, so it may or may not have gone out; a person has to check.
    FAILED = "failed"


class OutreachKind(StrEnum):
    RECRUITER_EMAIL = "recruiter_email"
    HIRING_MANAGER_EMAIL = "hiring_manager_email"
    ALUMNI_EMAIL = "alumni_email"
    LINKEDIN_CONNECTION_NOTE = "linkedin_connection_note"
    LINKEDIN_MESSAGE = "linkedin_message"
    FOLLOW_UP_EMAIL = "follow_up_email"
    # Back in touch with someone who asked for it, on the day they gave.
    CHECK_IN_EMAIL = "check_in_email"


LINKEDIN_KINDS = frozenset({OutreachKind.LINKEDIN_CONNECTION_NOTE, OutreachKind.LINKEDIN_MESSAGE})


def channel_for(kind: OutreachKind) -> OutreachChannel:
    return OutreachChannel.LINKEDIN if kind in LINKEDIN_KINDS else OutreachChannel.EMAIL


# A follow-up can still be withdrawn from any of these when its thread gets an answer.
UNSENT = frozenset(
    {
        OutreachStatus.DRAFT,
        OutreachStatus.PENDING_REVIEW,
        OutreachStatus.APPROVED,
        OutreachStatus.SCHEDULED,
    }
)

OUTREACH_TRANSITIONS: dict[OutreachStatus, frozenset[OutreachStatus]] = {
    OutreachStatus.DRAFT: frozenset(
        {OutreachStatus.PENDING_REVIEW, OutreachStatus.REJECTED, OutreachStatus.CANCELLED}
    ),
    OutreachStatus.PENDING_REVIEW: frozenset(
        {
            OutreachStatus.APPROVED,
            OutreachStatus.REJECTED,
            OutreachStatus.DRAFT,
            OutreachStatus.CANCELLED,
        }
    ),
    OutreachStatus.APPROVED: frozenset(
        {
            OutreachStatus.SCHEDULED,
            OutreachStatus.SENT,
            OutreachStatus.REJECTED,
            OutreachStatus.CANCELLED,
        }
    ),
    OutreachStatus.SCHEDULED: frozenset(
        {OutreachStatus.SENDING, OutreachStatus.REJECTED, OutreachStatus.CANCELLED}
    ),
    OutreachStatus.SENDING: frozenset({OutreachStatus.SENT, OutreachStatus.FAILED}),
    OutreachStatus.SENT: frozenset({OutreachStatus.REPLIED, OutreachStatus.BOUNCED}),
    OutreachStatus.FAILED: frozenset({OutreachStatus.REJECTED}),
    OutreachStatus.REPLIED: frozenset(),
    OutreachStatus.BOUNCED: frozenset(),
    OutreachStatus.REJECTED: frozenset(),
    OutreachStatus.CANCELLED: frozenset(),
}

outreach_machine = StateMachine(OUTREACH_TRANSITIONS)
