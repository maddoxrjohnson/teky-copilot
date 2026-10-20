from enum import StrEnum

from teky.domain.state import StateMachine


class OutreachStatus(StrEnum):
    DRAFT = "draft"
    PENDING_REVIEW = "pending_review"
    APPROVED = "approved"
    SCHEDULED = "scheduled"
    SENT = "sent"
    REJECTED = "rejected"
    FAILED = "failed"


OUTREACH_TRANSITIONS: dict[OutreachStatus, frozenset[OutreachStatus]] = {
    OutreachStatus.DRAFT: frozenset({OutreachStatus.PENDING_REVIEW, OutreachStatus.REJECTED}),
    OutreachStatus.PENDING_REVIEW: frozenset(
        {OutreachStatus.APPROVED, OutreachStatus.REJECTED, OutreachStatus.DRAFT}
    ),
    OutreachStatus.APPROVED: frozenset(
        {OutreachStatus.SCHEDULED, OutreachStatus.SENT, OutreachStatus.REJECTED}
    ),
    OutreachStatus.SCHEDULED: frozenset(
        {OutreachStatus.SENT, OutreachStatus.FAILED, OutreachStatus.REJECTED}
    ),
    OutreachStatus.FAILED: frozenset({OutreachStatus.SCHEDULED, OutreachStatus.REJECTED}),
    OutreachStatus.SENT: frozenset(),
    OutreachStatus.REJECTED: frozenset(),
}

outreach_machine = StateMachine(OUTREACH_TRANSITIONS)
