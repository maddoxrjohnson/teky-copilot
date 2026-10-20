"""domain schema

Revision ID: 0002
Revises: 0001
Create Date: 2026-10-19
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from pgvector.sqlalchemy import Vector
from sqlalchemy.dialects import postgresql

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

ENUMS = {
    "ats_provider": ("greenhouse", "lever", "ashby", "workday", "smartrecruiters", "other"),
    "workplace": ("onsite", "hybrid", "remote", "unknown"),
    "job_source": (
        "linkedin",
        "handshake",
        "indeed",
        "hiringcafe",
        "greenhouse",
        "lever",
        "ashby",
        "workday",
        "smartrecruiters",
        "manual",
    ),
    "application_status": (
        "discovered",
        "matched",
        "tailored",
        "pending_review",
        "approved",
        "submitting",
        "submitted",
        "needs_human",
        "failed",
        "rejected",
        "withdrawn",
    ),
    "application_channel": ("ats", "copilot"),
    "outreach_channel": ("email", "linkedin"),
    "outreach_status": (
        "draft",
        "pending_review",
        "approved",
        "scheduled",
        "sent",
        "rejected",
        "failed",
    ),
    "review_kind": ("application", "outreach", "needs_human"),
    "review_status": ("pending", "approved", "rejected", "dismissed"),
}


def enum(name: str) -> postgresql.ENUM:
    # Types are created up front so tables sharing one (ats_provider) don't race to create it.
    return postgresql.ENUM(*ENUMS[name], name=name, create_type=False)


def pk() -> sa.Column[sa.Uuid[str]]:
    return sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False)


def timestamps() -> list[sa.Column[sa.DateTime]]:
    return [
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
    ]


def upgrade() -> None:
    bind = op.get_bind()
    for name, values in ENUMS.items():
        postgresql.ENUM(*values, name=name).create(bind)

    op.create_table(
        "companies",
        pk(),
        sa.Column("name", sa.String(length=300), nullable=False),
        sa.Column("normalized_name", sa.String(length=300), nullable=False),
        sa.Column("domain", sa.String(length=255), nullable=True),
        sa.Column("ats_provider", enum("ats_provider"), nullable=True),
        sa.Column("ats_slug", sa.String(length=255), nullable=True),
        sa.Column("careers_url", sa.Text(), nullable=True),
        *timestamps(),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_companies")),
        sa.UniqueConstraint("normalized_name", name=op.f("uq_companies_normalized_name")),
    )

    op.create_table(
        "jobs",
        pk(),
        sa.Column("company_id", sa.Uuid(), nullable=False),
        sa.Column("title", sa.String(length=500), nullable=False),
        sa.Column("location", sa.String(length=300), nullable=True),
        sa.Column("workplace", enum("workplace"), server_default="unknown", nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("apply_url", sa.Text(), nullable=False),
        sa.Column("ats_provider", enum("ats_provider"), nullable=True),
        sa.Column("ats_job_id", sa.String(length=255), nullable=True),
        sa.Column("posted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("closed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("fit_score", sa.Float(), nullable=True),
        sa.Column("dedupe_key", sa.String(length=64), nullable=False),
        sa.Column("embedding", Vector(1024), nullable=True),
        *timestamps(),
        sa.ForeignKeyConstraint(
            ["company_id"], ["companies.id"], name=op.f("fk_jobs_company_id_companies")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_jobs")),
        sa.UniqueConstraint(
            "ats_provider", "ats_job_id", name=op.f("uq_jobs_ats_provider_ats_job_id")
        ),
        sa.UniqueConstraint("dedupe_key", name=op.f("uq_jobs_dedupe_key")),
    )
    op.create_index(op.f("ix_jobs_company_id"), "jobs", ["company_id"])

    op.create_table(
        "job_sources",
        pk(),
        sa.Column("job_id", sa.Uuid(), nullable=False),
        sa.Column("source", enum("job_source"), nullable=False),
        sa.Column("external_id", sa.String(length=255), nullable=False),
        sa.Column("url", sa.Text(), nullable=False),
        sa.Column(
            "seen_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
        ),
        sa.Column("raw", postgresql.JSONB(), server_default="{}", nullable=False),
        *timestamps(),
        sa.ForeignKeyConstraint(
            ["job_id"], ["jobs.id"], name=op.f("fk_job_sources_job_id_jobs"), ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_job_sources")),
        sa.UniqueConstraint(
            "source", "external_id", name=op.f("uq_job_sources_source_external_id")
        ),
    )
    op.create_index(op.f("ix_job_sources_job_id"), "job_sources", ["job_id"])

    op.create_table(
        "resume_versions",
        pk(),
        sa.Column("job_id", sa.Uuid(), nullable=True),
        sa.Column("tex_source", sa.Text(), nullable=False),
        sa.Column("pdf_path", sa.Text(), nullable=True),
        sa.Column("source_fact_ids", sa.ARRAY(sa.String()), server_default="{}", nullable=False),
        sa.Column("verified", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        *timestamps(),
        sa.ForeignKeyConstraint(
            ["job_id"],
            ["jobs.id"],
            name=op.f("fk_resume_versions_job_id_jobs"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_resume_versions")),
    )
    op.create_index(op.f("ix_resume_versions_job_id"), "resume_versions", ["job_id"])

    op.create_table(
        "applications",
        pk(),
        sa.Column("job_id", sa.Uuid(), nullable=False),
        sa.Column(
            "status", enum("application_status"), server_default="discovered", nullable=False
        ),
        sa.Column("channel", enum("application_channel"), nullable=False),
        sa.Column("resume_version_id", sa.Uuid(), nullable=True),
        sa.Column("answers", postgresql.JSONB(), server_default="{}", nullable=False),
        sa.Column("failure_reason", sa.Text(), nullable=True),
        sa.Column("submitted_at", sa.DateTime(timezone=True), nullable=True),
        *timestamps(),
        sa.ForeignKeyConstraint(["job_id"], ["jobs.id"], name=op.f("fk_applications_job_id_jobs")),
        sa.ForeignKeyConstraint(
            ["resume_version_id"],
            ["resume_versions.id"],
            name=op.f("fk_applications_resume_version_id_resume_versions"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_applications")),
        sa.UniqueConstraint("job_id", name=op.f("uq_applications_job_id")),
    )
    op.create_index(op.f("ix_applications_status"), "applications", ["status"])

    op.create_table(
        "contacts",
        pk(),
        sa.Column("company_id", sa.Uuid(), nullable=False),
        sa.Column("full_name", sa.String(length=300), nullable=False),
        sa.Column("title", sa.String(length=300), nullable=True),
        sa.Column("email", sa.String(length=320), nullable=True),
        sa.Column("linkedin_url", sa.Text(), nullable=True),
        sa.Column("source", sa.String(length=100), nullable=False),
        sa.Column("confidence", sa.Float(), nullable=False),
        *timestamps(),
        sa.ForeignKeyConstraint(
            ["company_id"], ["companies.id"], name=op.f("fk_contacts_company_id_companies")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_contacts")),
    )
    op.create_index(op.f("ix_contacts_company_id"), "contacts", ["company_id"])

    op.create_table(
        "outreach_drafts",
        pk(),
        sa.Column("contact_id", sa.Uuid(), nullable=False),
        sa.Column("application_id", sa.Uuid(), nullable=True),
        sa.Column("channel", enum("outreach_channel"), nullable=False),
        sa.Column("status", enum("outreach_status"), server_default="draft", nullable=False),
        sa.Column("subject", sa.String(length=500), nullable=True),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("scheduled_for", sa.DateTime(timezone=True), nullable=True),
        sa.Column("sent_at", sa.DateTime(timezone=True), nullable=True),
        *timestamps(),
        sa.ForeignKeyConstraint(
            ["application_id"],
            ["applications.id"],
            name=op.f("fk_outreach_drafts_application_id_applications"),
        ),
        sa.ForeignKeyConstraint(
            ["contact_id"], ["contacts.id"], name=op.f("fk_outreach_drafts_contact_id_contacts")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_outreach_drafts")),
    )
    op.create_index(
        op.f("ix_outreach_drafts_application_id"), "outreach_drafts", ["application_id"]
    )
    op.create_index(op.f("ix_outreach_drafts_contact_id"), "outreach_drafts", ["contact_id"])
    op.create_index(op.f("ix_outreach_drafts_status"), "outreach_drafts", ["status"])

    op.create_table(
        "review_items",
        pk(),
        sa.Column("kind", enum("review_kind"), nullable=False),
        sa.Column("status", enum("review_status"), server_default="pending", nullable=False),
        sa.Column("subject_id", sa.Uuid(), nullable=False),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
        *timestamps(),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_review_items")),
    )
    op.create_index(
        "uq_review_items_pending_subject",
        "review_items",
        ["subject_id"],
        unique=True,
        postgresql_where=sa.text("status = 'pending'"),
    )
    op.create_index(
        "ix_review_items_pending",
        "review_items",
        ["kind", "created_at"],
        postgresql_where=sa.text("status = 'pending'"),
    )

    op.create_table(
        "events",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column("entity_type", sa.String(length=50), nullable=False),
        sa.Column("entity_id", sa.Uuid(), nullable=False),
        sa.Column("kind", sa.String(length=100), nullable=False),
        sa.Column("payload", postgresql.JSONB(), server_default="{}", nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_events")),
    )
    op.create_index("ix_events_entity", "events", ["entity_type", "entity_id"])


def downgrade() -> None:
    for table in (
        "events",
        "review_items",
        "outreach_drafts",
        "contacts",
        "applications",
        "resume_versions",
        "job_sources",
        "jobs",
        "companies",
    ):
        op.drop_table(table)

    bind = op.get_bind()
    for name in reversed(ENUMS):
        postgresql.ENUM(name=name).drop(bind)
