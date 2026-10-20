import uuid
from datetime import datetime
from enum import StrEnum
from typing import Any

from pgvector.sqlalchemy import Vector
from sqlalchemy import (
    ARRAY,
    BigInteger,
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
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from teky.db.base import Base, TimestampMixin, UUIDPrimaryKey
from teky.domain.applications import ApplicationStatus
from teky.domain.enums import (
    ApplicationChannel,
    AtsProvider,
    JobSource,
    OutreachChannel,
    ReviewKind,
    ReviewStatus,
    Workplace,
)
from teky.domain.outreach import OutreachStatus

EMBEDDING_DIM = 1024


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
    apply_url: Mapped[str] = mapped_column(Text)
    ats_provider: Mapped[AtsProvider | None] = mapped_column(ats_provider_enum)
    ats_job_id: Mapped[str | None] = mapped_column(String(255))
    posted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    fit_score: Mapped[float | None] = mapped_column(Float)
    dedupe_key: Mapped[str] = mapped_column(String(64), unique=True)
    embedding: Mapped[list[float] | None] = mapped_column(Vector(EMBEDDING_DIM))

    # Lazy loads can't run under asyncio, so these are only ever loaded explicitly.
    company: Mapped[Company] = relationship(lazy="raise")
    sources: Mapped[list["JobSourceRecord"]] = relationship(
        lazy="raise", order_by="JobSourceRecord.seen_at.desc()"
    )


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


class Application(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "applications"

    job_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("jobs.id"), unique=True)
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
    answers: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, server_default="{}")
    failure_reason: Mapped[str | None] = mapped_column(Text)
    submitted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    job: Mapped[Job] = relationship(lazy="raise")


class Contact(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "contacts"

    company_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("companies.id"), index=True)
    full_name: Mapped[str] = mapped_column(String(300))
    title: Mapped[str | None] = mapped_column(String(300))
    email: Mapped[str | None] = mapped_column(String(320))
    linkedin_url: Mapped[str | None] = mapped_column(Text)
    source: Mapped[str] = mapped_column(String(100))
    confidence: Mapped[float] = mapped_column(Float)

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
    subject: Mapped[str | None] = mapped_column(String(500))
    body: Mapped[str] = mapped_column(Text)
    scheduled_for: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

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


class IngestedEmail(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "ingested_emails"

    gmail_id: Mapped[str] = mapped_column(String(64), unique=True)
    # Null when no parser recognized the message; it is still recorded so it isn't refetched.
    source: Mapped[JobSource | None] = mapped_column(pg_enum(JobSource, "job_source"))
    received_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    parsed_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    error: Mapped[str | None] = mapped_column(Text)
