from enum import StrEnum

from teky.domain.state import StateMachine


class ApplicationStatus(StrEnum):
    DISCOVERED = "discovered"
    MATCHED = "matched"
    TAILORED = "tailored"
    PENDING_REVIEW = "pending_review"
    APPROVED = "approved"
    SUBMITTING = "submitting"
    SUBMITTED = "submitted"
    NEEDS_HUMAN = "needs_human"
    # Approved, but the submit hit a CAPTCHA; his to finish, like needs_human.
    CAPTCHA = "captcha"
    FAILED = "failed"
    REJECTED = "rejected"
    WITHDRAWN = "withdrawn"


# What came back from the company, recorded by hand once an application is in.
class ApplicationOutcome(StrEnum):
    NONE = "none"
    REJECTED = "rejected"
    INTERVIEW = "interview"
    OFFER = "offer"


class InterviewKind(StrEnum):
    """A stage of interviewing; an application can go through several."""

    ONLINE_ASSESSMENT = "online_assessment"
    PHONE_SCREEN = "phone_screen"
    TECHNICAL = "technical"
    BEHAVIORAL = "behavioral"
    ONSITE = "onsite"
    OTHER = "other"


_HUMAN_EXITS = frozenset(
    {
        ApplicationStatus.SUBMITTED,
        ApplicationStatus.TAILORED,
        ApplicationStatus.PENDING_REVIEW,
        ApplicationStatus.APPROVED,
        ApplicationStatus.REJECTED,
        ApplicationStatus.FAILED,
        ApplicationStatus.WITHDRAWN,
    }
)

APPLICATION_TRANSITIONS: dict[ApplicationStatus, frozenset[ApplicationStatus]] = {
    ApplicationStatus.DISCOVERED: frozenset(
        {ApplicationStatus.MATCHED, ApplicationStatus.NEEDS_HUMAN, ApplicationStatus.REJECTED}
    ),
    # Withdrawn before submitting only when the job turns out to have no description; the job
    # goes back to waiting for one and can get a new application later.
    ApplicationStatus.MATCHED: frozenset(
        {
            ApplicationStatus.TAILORED,
            ApplicationStatus.NEEDS_HUMAN,
            ApplicationStatus.REJECTED,
            ApplicationStatus.WITHDRAWN,
        }
    ),
    ApplicationStatus.TAILORED: frozenset(
        {
            ApplicationStatus.PENDING_REVIEW,
            ApplicationStatus.NEEDS_HUMAN,
            ApplicationStatus.REJECTED,
        }
    ),
    ApplicationStatus.PENDING_REVIEW: frozenset(
        {ApplicationStatus.APPROVED, ApplicationStatus.REJECTED, ApplicationStatus.TAILORED}
    ),
    # Back to review when the extension reads a form whose answers nobody has approved yet, and
    # back to needs_human (or captcha, for a form a CAPTCHA held) when a form sent to the user's
    # Chrome is taken back for Teky to finish.
    ApplicationStatus.APPROVED: frozenset(
        {
            ApplicationStatus.SUBMITTING,
            ApplicationStatus.PENDING_REVIEW,
            ApplicationStatus.NEEDS_HUMAN,
            ApplicationStatus.CAPTCHA,
            ApplicationStatus.REJECTED,
        }
    ),
    ApplicationStatus.SUBMITTING: frozenset(
        {
            ApplicationStatus.SUBMITTED,
            ApplicationStatus.NEEDS_HUMAN,
            ApplicationStatus.CAPTCHA,
            ApplicationStatus.FAILED,
        }
    ),
    # Straight to submitted once the ATS's own email, or its page in a window the user finished,
    # confirms a submit Teky couldn't see through itself.
    ApplicationStatus.NEEDS_HUMAN: _HUMAN_EXITS,
    ApplicationStatus.CAPTCHA: _HUMAN_EXITS,
    ApplicationStatus.FAILED: frozenset(
        {ApplicationStatus.PENDING_REVIEW, ApplicationStatus.REJECTED}
    ),
    ApplicationStatus.SUBMITTED: frozenset({ApplicationStatus.WITHDRAWN}),
    ApplicationStatus.REJECTED: frozenset(),
    ApplicationStatus.WITHDRAWN: frozenset(),
}

application_machine = StateMachine(APPLICATION_TRANSITIONS)

# Waiting on the user to finish by hand.
WITH_A_PERSON = frozenset({ApplicationStatus.NEEDS_HUMAN, ApplicationStatus.CAPTCHA})

# A resume can be (re)made for these; needs_human included, since a failed tailoring lands there.
TAILORABLE = frozenset(
    {
        ApplicationStatus.MATCHED,
        ApplicationStatus.PENDING_REVIEW,
        ApplicationStatus.NEEDS_HUMAN,
        ApplicationStatus.CAPTCHA,
    }
)
