import uuid
from datetime import date, datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import (
    ARRAY,
    BigInteger,
    ColumnElement,
    Date,
    DateTime,
    Enum,
    Float,
    ForeignKey,
    Identity,
    Index,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    func,
    or_,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from teky.db.base import Base, TimestampMixin, UUIDPrimaryKey
from teky.domain.applications import ApplicationOutcome, ApplicationStatus
from teky.domain.contacts import contact_key
from teky.domain.enums import (
    ApplicationChannel,
    AtsProvider,
    ContactKind,
    DescriptionSource,
    EmailStatus,
    JobSource,
    MeaningDecider,
    NotificationKind,
    NotificationStatus,
    OutreachChannel,
    RatingSource,
    RatingVerdict,
    ResumeMode,
    ReviewKind,
    ReviewStatus,
    Workplace,
)
from teky.domain.jobs import usable_description
from teky.domain.outreach import OutreachKind, OutreachStatus


def pg_enum(enum: type[StrEnum], name: str) -> Enum:
    return Enum(
        enum,
        name=name,
        values_callable=lambda members: [m.value for m in members],
        validate_strings=True,
    )


ats_provider_enum = pg_enum(AtsProvider, "ats_provider")


class Company(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "companies"

    name: Mapped[str] = mapped_column(String(300))
    normalized_name: Mapped[str] = mapped_column(String(300), unique=True)
    domain: Mapped[str | None] = mapped_column(String(255))
    ats_provider: Mapped[AtsProvider | None] = mapped_column(ats_provider_enum)
    ats_slug: Mapped[str | None] = mapped_column(String(255))
    careers_url: Mapped[str | None] = mapped_column(Text)
    # Set whether or not discovery found a board, so misses aren't re-probed every run.
    ats_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Whether the hourly poll reads this company's board for new jobs.
    watched: Mapped[bool] = mapped_column(default=False, server_default=text("false"))
    board_polled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    board_poll_failures: Mapped[int] = mapped_column(default=0, server_default="0")
    board_poll_error: Mapped[str | None] = mapped_column(Text)
    # How it got on the list: discovered, search, adzuna, feed, company_list or user. A plain
    # string so a new source needs no migration.
    watch_source: Mapped[str | None] = mapped_column(String(20))


def _role_key(context: Any) -> str:
    return str(context.get_current_parameters()["dedupe_key"])


class Job(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "jobs"
    __table_args__ = (UniqueConstraint("ats_provider", "ats_job_id"),)

    company_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("companies.id"), index=True)
    title: Mapped[str] = mapped_column(String(500))
    location: Mapped[str | None] = mapped_column(String(300))
    workplace: Mapped[Workplace] = mapped_column(
        pg_enum(Workplace, "workplace"), default=Workplace.UNKNOWN, server_default="unknown"
    )
    description: Mapped[str | None] = mapped_column(Text)
    description_source: Mapped[DescriptionSource | None] = mapped_column(
        pg_enum(DescriptionSource, "description_source")
    )
    apply_url: Mapped[str] = mapped_column(Text)
    ats_provider: Mapped[AtsProvider | None] = mapped_column(ats_provider_enum)
    ats_job_id: Mapped[str | None] = mapped_column(String(255))
    posted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Last poll that found the job on its company's board, and the polls since that missed it.
    board_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    board_missed_polls: Mapped[int] = mapped_column(default=0, server_default="0")
    fit_score: Mapped[float | None] = mapped_column(Float)
    # The score was given without the description it has now (or without one at all), so it
    # can't make an application; the next pass rescores it once a description is there.
    fit_provisional: Mapped[bool] = mapped_column(default=False, server_default=text("false"))
    dedupe_key: Mapped[str] = mapped_column(String(64), unique=True)
    # The dedupe key it was first seen under. A re-post of the role becomes a job of its own and
    # takes over the dedupe key; the role key keeps every posting of the role together.
    role_key: Mapped[str] = mapped_column(String(64), index=True, default=_role_key)

    # Lazy loads can't run under asyncio, so these are only ever loaded explicitly.
    company: Mapped[Company] = relationship(lazy="raise")
    sources: Mapped[list["JobSourceRecord"]] = relationship(
        lazy="raise", order_by="JobSourceRecord.seen_at.desc()"
    )

    @property
    def platforms(self) -> list[JobSource]:
        """Where the job was seen, most recent first, once each. Needs `sources` loaded."""
        return list(dict.fromkeys(s.source for s in self.sources))

    @property
    def has_description(self) -> bool:
        return self.description_source is not DescriptionSource.SNIPPET and usable_description(
            self.description
        )


class JobRating(UUIDPrimaryKey, TimestampMixin, Base):
    """What the user thought of a job. Each Teky has one user, so a job has one rating."""

    __tablename__ = "job_ratings"

    job_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("jobs.id", ondelete="CASCADE"), unique=True
    )
    verdict: Mapped[RatingVerdict] = mapped_column(pg_enum(RatingVerdict, "rating_verdict"))
    reason: Mapped[str | None] = mapped_column(Text)
    source: Mapped[RatingSource] = mapped_column(pg_enum(RatingSource, "rating_source"))
    rated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class JobSourceRecord(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "job_sources"
    __table_args__ = (UniqueConstraint("source", "external_id"),)

    job_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("jobs.id", ondelete="CASCADE"), index=True)
    source: Mapped[JobSource] = mapped_column(pg_enum(JobSource, "job_source"))
    external_id: Mapped[str] = mapped_column(String(255))
    url: Mapped[str] = mapped_column(Text)
    seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    raw: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, server_default="{}")


class ResumeVersion(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "resume_versions"

    job_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("jobs.id", ondelete="SET NULL"), index=True
    )
    tex_source: Mapped[str] = mapped_column(Text)
    pdf_path: Mapped[str | None] = mapped_column(Text)
    source_fact_ids: Mapped[list[str]] = mapped_column(
        ARRAY(String), default=list, server_default="{}"
    )
    verified: Mapped[bool] = mapped_column(default=False, server_default=text("false"))
    # A TailoredSnapshot; null for versions made before tailoring recorded one.
    tailored: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    # The user's uploaded PDF, attached as it is, with no tex behind it.
    original: Mapped[bool] = mapped_column(default=False, server_default=text("false"))


class Application(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "applications"

    job_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("jobs.id"), index=True)
    status: Mapped[ApplicationStatus] = mapped_column(
        pg_enum(ApplicationStatus, "application_status"),
        default=ApplicationStatus.DISCOVERED,
        server_default="discovered",
        index=True,
    )
    channel: Mapped[ApplicationChannel] = mapped_column(
        pg_enum(ApplicationChannel, "application_channel")
    )
    resume_version_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("resume_versions.id"))
    # Overrides the preferences' resume mode for this application; null follows them.
    resume_mode: Mapped[ResumeMode | None] = mapped_column(pg_enum(ResumeMode, "resume_mode"))
    failure_reason: Mapped[str | None] = mapped_column(Text)
    submitted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Committed just before the submit button is clicked, so a crash mid-submit can never lead to
    # a second click, even if the application is approved again.
    applied_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # This approval submits for real even while dry run is on. Every approval sets it afresh, so it
    # never carries over to a form that changed and was approved again.
    submit_live: Mapped[bool] = mapped_column(default=False, server_default=text("false"))
    # When the filled form was handed to the user in a window of their own to finish.
    handed_off_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Set once the sweep has queued contact discovery and suggested drafts, so it happens once.
    outreach_suggested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    outcome: Mapped[ApplicationOutcome] = mapped_column(
        pg_enum(ApplicationOutcome, "application_outcome"),
        default=ApplicationOutcome.NONE,
        server_default="none",
    )
    outcome_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # A dry-run practice fill: it never emails the user, never counts in their stats and can't be
    # approved until it's made real.
    practice: Mapped[bool] = mapped_column(default=False, server_default=text("false"))

    job: Mapped[Job] = relationship(lazy="raise")


def holds_job() -> ColumnElement[bool]:
    # An application withdrawn before anything reached the company (one made for a job with no
    # description) leaves its job free for a new one.
    return or_(
        Application.status != ApplicationStatus.WITHDRAWN,
        Application.applied_at.is_not(None),
        Application.submitted_at.is_not(None),
    )


FINISHED = (
    ApplicationStatus.SUBMITTED,
    ApplicationStatus.REJECTED,
    ApplicationStatus.WITHDRAWN,
    ApplicationStatus.FAILED,
)


def in_flight() -> ColumnElement[bool]:
    return Application.status.not_in(FINISHED)


# One application on its way per job; a finished one doesn't stop the user applying again.
Index(
    "uq_applications_job_in_flight", Application.job_id, unique=True, postgresql_where=in_flight()
)


class PreparedForm(UUIDPrimaryKey, TimestampMixin, Base):
    """The filled-in (unsubmitted) form an application is reviewed on, replaced on each prepare."""

    __tablename__ = "prepared_forms"

    application_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("applications.id", ondelete="CASCADE"), unique=True
    )
    resume_version_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("resume_versions.id", ondelete="SET NULL")
    )
    adapter: Mapped[str] = mapped_column(String(50))
    form_url: Mapped[str] = mapped_column(Text)
    # FormField, Answer, Unanswered, Blocker and FilledField dumps, in page order.
    fields: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, default=list, server_default="[]")
    answers: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, default=list, server_default="[]")
    unanswered: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, default=list, server_default="[]"
    )
    blockers: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, default=list, server_default="[]")
    fill_report: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, default=list, server_default="[]"
    )
    screenshot_path: Mapped[str | None] = mapped_column(Text)
    # Taken at the end of a submit or dry run.
    final_screenshot_path: Mapped[str | None] = mapped_column(Text)
    confirmation_text: Mapped[str | None] = mapped_column(Text)
    prepared_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    edited_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


def _contact_key(context: Any) -> str:
    return contact_key(context.get_current_parameters()["full_name"])


class Contact(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "contacts"
    __table_args__ = (UniqueConstraint("company_id", "normalized_name"),)

    company_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("companies.id"), index=True)
    full_name: Mapped[str] = mapped_column(String(300))
    normalized_name: Mapped[str] = mapped_column(String(300), default=_contact_key)
    title: Mapped[str | None] = mapped_column(String(300))
    team: Mapped[str | None] = mapped_column(String(200))
    kind: Mapped[ContactKind] = mapped_column(
        pg_enum(ContactKind, "contact_kind"), default=ContactKind.OTHER, server_default="other"
    )
    email: Mapped[str | None] = mapped_column(String(320))
    email_status: Mapped[EmailStatus] = mapped_column(
        pg_enum(EmailStatus, "email_status"),
        default=EmailStatus.UNVERIFIED,
        server_default="unverified",
    )
    email_confidence: Mapped[float | None] = mapped_column(Float)
    # Kept as data only: Teky never fetches LinkedIn.
    linkedin_url: Mapped[str | None] = mapped_column(Text)
    github_login: Mapped[str | None] = mapped_column(String(100))
    # Every source that found this person, comma separated, the most trusted first.
    source: Mapped[str] = mapped_column(String(100))
    source_url: Mapped[str | None] = mapped_column(Text)
    confidence: Mapped[float] = mapped_column(Float)
    # Went to the user's school, whatever their role; a recruiter can be an alum too.
    alumni: Mapped[bool] = mapped_column(default=False, server_default=text("false"))
    notes: Mapped[str | None] = mapped_column(Text)
    discovered_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    # Set once the user corrects anything; rediscovery then only fills gaps.
    edited_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    replied_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # They asked the user to get back in touch then; Teky drafts that email on the day.
    check_in_on: Mapped[date | None] = mapped_column(Date)
    check_in_note: Mapped[str | None] = mapped_column(Text)

    company: Mapped[Company] = relationship(lazy="raise")


class OutreachDraft(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "outreach_drafts"

    contact_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("contacts.id"), index=True)
    application_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("applications.id"), index=True
    )
    channel: Mapped[OutreachChannel] = mapped_column(pg_enum(OutreachChannel, "outreach_channel"))
    status: Mapped[OutreachStatus] = mapped_column(
        pg_enum(OutreachStatus, "outreach_status"),
        default=OutreachStatus.DRAFT,
        server_default="draft",
        index=True,
    )
    # Null for drafts written by hand or before drafting recorded one.
    kind: Mapped[OutreachKind | None] = mapped_column(pg_enum(OutreachKind, "outreach_kind"))
    subject: Mapped[str | None] = mapped_column(String(500))
    body: Mapped[str] = mapped_column(Text)
    # The address the reviewer saw. Sending goes here, never to whatever the contact holds by then.
    to_email: Mapped[str | None] = mapped_column(String(320))
    to_name: Mapped[str | None] = mapped_column(String(300))
    # Master resume facts the draft says it draws on; the truthfulness check holds it to them.
    fact_ids: Mapped[list[str]] = mapped_column(ARRAY(String), default=list, server_default="{}")
    violations: Mapped[list[str]] = mapped_column(JSONB, default=list, server_default="[]")
    # Unique, so a thread can only ever get one automated follow-up.
    follow_up_of_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("outreach_drafts.id"), unique=True
    )
    scheduled_for: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Committed just before Gmail is called, so a crash mid-send can never lead to a second send.
    send_claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    gmail_message_id: Mapped[str | None] = mapped_column(String(64))
    gmail_thread_id: Mapped[str | None] = mapped_column(String(64), index=True)
    # The RFC 822 Message-ID, which a follow-up's In-Reply-To and References point at.
    rfc_message_id: Mapped[str | None] = mapped_column(Text)
    thread_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    replied_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    bounced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    failure_reason: Mapped[str | None] = mapped_column(Text)

    contact: Mapped[Contact] = relationship(lazy="raise")


class ReviewItem(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "review_items"
    __table_args__ = (
        Index(
            "uq_review_items_pending_subject",
            "subject_id",
            unique=True,
            postgresql_where=text("status = 'pending'"),
        ),
        Index(
            "ix_review_items_pending",
            "kind",
            "created_at",
            postgresql_where=text("status = 'pending'"),
        ),
    )

    kind: Mapped[ReviewKind] = mapped_column(pg_enum(ReviewKind, "review_kind"))
    status: Mapped[ReviewStatus] = mapped_column(
        pg_enum(ReviewStatus, "review_status"),
        default=ReviewStatus.PENDING,
        server_default="pending",
    )
    subject_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    reason: Mapped[str | None] = mapped_column(Text)
    notes: Mapped[str | None] = mapped_column(Text)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Event(Base):
    __tablename__ = "events"
    __table_args__ = (Index("ix_events_entity", "entity_type", "entity_id"),)

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    entity_type: Mapped[str] = mapped_column(String(50))
    entity_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    kind: Mapped[str] = mapped_column(String(100))
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, server_default="{}")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class OAuthCredential(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "oauth_credentials"

    provider: Mapped[str] = mapped_column(String(50), unique=True)
    encrypted_token: Mapped[bytes] = mapped_column(LargeBinary)
    scopes: Mapped[list[str]] = mapped_column(ARRAY(String), default=list, server_default="{}")
    # When the user last went through the consent screen; a refresh doesn't move it.
    connected_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    # Set once Google refuses to refresh the token, until the next consent.
    expired_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class IngestedEmail(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "ingested_emails"

    gmail_id: Mapped[str] = mapped_column(String(64), unique=True)
    # Null when no parser recognized the message; it is still recorded so it isn't refetched.
    source: Mapped[JobSource | None] = mapped_column(pg_enum(JobSource, "job_source"))
    received_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    parsed_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    error: Mapped[str | None] = mapped_column(Text)


class Notification(UUIDPrimaryKey, TimestampMixin, Base):
    """An outbox row, written in the transaction that calls for it and sent by the worker."""

    __tablename__ = "notifications"
    __table_args__ = (
        Index("ix_notifications_due", "available_at", postgresql_where=text("status = 'pending'")),
    )

    kind: Mapped[NotificationKind] = mapped_column(pg_enum(NotificationKind, "notification_kind"))
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, server_default="{}")
    status: Mapped[NotificationStatus] = mapped_column(
        pg_enum(NotificationStatus, "notification_status"),
        default=NotificationStatus.PENDING,
        server_default="pending",
    )
    attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    available_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    # Keeps a scheduled notification (one digest a day) from being written twice.
    dedupe_key: Mapped[str | None] = mapped_column(String(200), unique=True)
    last_error: Mapped[str | None] = mapped_column(Text)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class FeedCursor(Base):
    """Where each public job list was last read up to."""

    __tablename__ = "feed_cursors"

    name: Mapped[str] = mapped_column(String(50), primary_key=True)
    last_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Whatever the feed needs to read only what's new: an ETag, the newest posting time.
    cursor: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, server_default="{}")
    failures: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    error: Mapped[str | None] = mapped_column(Text)


class CopilotPairing(UUIDPrimaryKey, TimestampMixin, Base):
    """A browser extension paired with this Teky; only the token's hash is kept."""

    __tablename__ = "copilot_pairings"

    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    label: Mapped[str | None] = mapped_column(String(100))
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # What the extension last said it was running; null for builds from before it said.
    extension_version: Mapped[str | None] = mapped_column(String(32))


class AtsAccount(UUIDPrimaryKey, TimestampMixin, Base):
    """A candidate account Teky made on a company's ATS (Workday wants one per tenant), with
    the password it generated, encrypted the way OAuth tokens are."""

    __tablename__ = "ats_accounts"

    # The tenant's own host, like cvshealth.wd1.myworkdayjobs.com.
    tenant: Mapped[str] = mapped_column(String(255), unique=True)
    provider: Mapped[AtsProvider] = mapped_column(ats_provider_enum)
    email: Mapped[str] = mapped_column(String(320))
    encrypted_password: Mapped[bytes] = mapped_column(LargeBinary)
    # When the ATS accepted the email as confirmed, or first let Teky sign in.
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # When Teky last opened an emailed link; the link may have been spent, so it proves nothing
    # about verification, only that the account exists and which emails are already used up.
    link_opened_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # When Teky last asked the ATS to email a password reset; it asks once a day at most.
    password_reset_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # When Teky last clicked Resend Account Verification; it does so once a day at most.
    verify_resent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # When Teky last pressed Taleo's Register; it does so once a day at most.
    register_tried_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # A reset that still didn't get Teky signed in: no more tries there until it's cleared.
    reset_failed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class QuestionMeaning(TimestampMixin, Base):
    """Which group of wordings one normalised question wording belongs to; wordings sharing a
    group_id ask the same thing, so one saved answer can serve them all."""

    __tablename__ = "question_meanings"

    wording: Mapped[str] = mapped_column(Text, primary_key=True)
    group_id: Mapped[uuid.UUID] = mapped_column(Uuid, index=True)
    decided_by: Mapped[MeaningDecider] = mapped_column(pg_enum(MeaningDecider, "meaning_decider"))
    # The LLM model id and prompt version behind a model verdict; null for exact and human.
    model: Mapped[str | None] = mapped_column(String(100))
    prompt_version: Mapped[int | None] = mapped_column(Integer)
