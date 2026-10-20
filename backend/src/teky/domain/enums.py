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


class AtsProvider(StrEnum):
    GREENHOUSE = "greenhouse"
    LEVER = "lever"
    ASHBY = "ashby"
    WORKDAY = "workday"
    SMARTRECRUITERS = "smartrecruiters"
    OTHER = "other"


class Workplace(StrEnum):
    ONSITE = "onsite"
    HYBRID = "hybrid"
    REMOTE = "remote"
    UNKNOWN = "unknown"


class ApplicationChannel(StrEnum):
    ATS = "ats"
    COPILOT = "copilot"


class OutreachChannel(StrEnum):
    EMAIL = "email"
    LINKEDIN = "linkedin"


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


class EntityType(StrEnum):
    JOB = "job"
    APPLICATION = "application"
    OUTREACH = "outreach"
    REVIEW_ITEM = "review_item"
    INGEST_RUN = "ingest_run"
    COPILOT_PAIRING = "copilot_pairing"


class NotificationKind(StrEnum):
    NEEDS_HUMAN = "needs_human"
    DIGEST = "digest"


class NotificationStatus(StrEnum):
    PENDING = "pending"
    SENT = "sent"
    FAILED = "failed"
