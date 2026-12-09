from enum import StrEnum


class JobSource(StrEnum):
    LINKEDIN = "linkedin"
    HANDSHAKE = "handshake"
    INDEED = "indeed"
    HIRINGCAFE = "hiringcafe"
    GREENHOUSE = "greenhouse"
    LEVER = "lever"
    ASHBY = "ashby"
    WORKDAY = "workday"
    SMARTRECRUITERS = "smartrecruiters"
    MANUAL = "manual"
    ADZUNA = "adzuna"
    ICIMS = "icims"
    SUCCESSFACTORS = "successfactors"
    TALEO = "taleo"
    ORACLE = "oracle"
    # A public job list Teky reads, like a GitHub repo of new-grad roles.
    AGGREGATOR = "aggregator"


class DescriptionSource(StrEnum):
    ATS = "ats"
    ALERT = "alert"
    # Both come from the user: typed into the dashboard, or read off the listing they had open.
    PASTED = "pasted"
    EXTENSION = "extension"
    # An aggregator's truncated teaser: kept for the scorer, but it never counts as described.
    SNIPPET = "snippet"


class AtsProvider(StrEnum):
    GREENHOUSE = "greenhouse"
    LEVER = "lever"
    ASHBY = "ashby"
    WORKDAY = "workday"
    SMARTRECRUITERS = "smartrecruiters"
    OTHER = "other"
    ICIMS = "icims"
    SUCCESSFACTORS = "successfactors"
    TALEO = "taleo"
    ORACLE = "oracle"


class Workplace(StrEnum):
    ONSITE = "onsite"
    HYBRID = "hybrid"
    REMOTE = "remote"
    UNKNOWN = "unknown"


class ApplicationChannel(StrEnum):
    ATS = "ats"
    COPILOT = "copilot"
    # Sent by the user without Teky, and learned of from the company's confirmation email.
    OUTSIDE = "outside"


class ResumeMode(StrEnum):
    # The PDF the user uploaded, attached unchanged.
    AS_IS = "as_is"
    TAILORED = "tailored"


class OutreachChannel(StrEnum):
    EMAIL = "email"
    LINKEDIN = "linkedin"


class ContactKind(StrEnum):
    RECRUITER = "recruiter"
    HIRING_MANAGER = "hiring_manager"
    ENGINEER = "engineer"
    ALUMNI = "alumni"
    OTHER = "other"


class EmailStatus(StrEnum):
    # Confirmed by a verifier (Hunter) or by the user.
    VERIFIED = "verified"
    # Published by the person or company, or following a pattern seen on several addresses.
    LIKELY = "likely"
    UNVERIFIED = "unverified"
    INVALID = "invalid"


class ReviewKind(StrEnum):
    APPLICATION = "application"
    OUTREACH = "outreach"
    NEEDS_HUMAN = "needs_human"


class ReviewStatus(StrEnum):
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"
    # The subject moved on (e.g. sent back for re-tailoring) before anyone decided.
    DISMISSED = "dismissed"


class RatingVerdict(StrEnum):
    YES = "yes"
    MAYBE = "maybe"
    NO = "no"


class RatingSource(StrEnum):
    MANUAL = "manual"
    APPLIED = "applied"
    DISMISSED = "dismissed"


class EntityType(StrEnum):
    JOB = "job"
    APPLICATION = "application"
    OUTREACH = "outreach"
    REVIEW_ITEM = "review_item"
    INGEST_RUN = "ingest_run"
    COPILOT_PAIRING = "copilot_pairing"
    COMPANY = "company"
    CONTACT = "contact"


class MeaningDecider(StrEnum):
    EXACT = "exact"
    MODEL = "model"
    HUMAN = "human"


class NotificationKind(StrEnum):
    NEEDS_HUMAN = "needs_human"
    DIGEST = "digest"
    OUTREACH_REPLY = "outreach_reply"
    # Outreach that can't go out until the user does something (reconnect Gmail, check a send).
    OUTREACH_ATTENTION = "outreach_attention"
    # Gmail's refresh token is about to lapse and the user has to reconnect.
    GMAIL_EXPIRING = "gmail_expiring"
    # Teky reset the password of an account on an ATS, replacing whatever it was before.
    ATS_PASSWORD_RESET = "ats_password_reset"


class NotificationStatus(StrEnum):
    PENDING = "pending"
    SENT = "sent"
    FAILED = "failed"
