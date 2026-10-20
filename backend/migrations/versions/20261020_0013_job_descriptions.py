"""job descriptions: where they came from, provisional scores, shelved applications

Revision ID: 0013
Revises: 0012
Create Date: 2026-10-20
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0013"
down_revision: str | None = "0012"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

description_source = postgresql.ENUM(
    "ats", "alert", "pasted", "extension", name="description_source", create_type=False
)
HOLDS_JOB = "status <> 'withdrawn' OR applied_at IS NOT NULL OR submitted_at IS NOT NULL"


def upgrade() -> None:
    description_source.create(op.get_bind(), checkfirst=True)
    op.add_column("jobs", sa.Column("description_source", description_source, nullable=True))
    op.add_column(
        "jobs",
        sa.Column("fit_provisional", sa.Boolean(), server_default=sa.text("false"), nullable=False),
    )
    op.execute(
        "update jobs set description_source = "
        "case when ats_job_id is not null then 'ats' else 'alert' end::description_source "
        "where description is not null"
    )
    # Scored by the LLM without a description; a title rejected by the prefilter stays final.
    op.execute(
        "update jobs set fit_provisional = true "
        "where fit_score is not null "
        "and (description is null or length(btrim(description)) < 200) "
        "and not exists (select 1 from events e where e.entity_type = 'job' "
        "and e.entity_id = jobs.id and e.kind = 'fit_scored' and e.payload ? 'rejected')"
    )

    op.drop_constraint("uq_applications_job_id", "applications", type_="unique")
    op.create_index(
        "uq_applications_job_id",
        "applications",
        ["job_id"],
        unique=True,
        postgresql_where=sa.text(HOLDS_JOB),
    )
    op.create_index(op.f("ix_applications_job_id"), "applications", ["job_id"])


def downgrade() -> None:
    # Fails while a job has a withdrawn application and a newer one, as it should.
    op.drop_index(op.f("ix_applications_job_id"), table_name="applications")
    op.drop_index("uq_applications_job_id", table_name="applications")
    op.create_unique_constraint("uq_applications_job_id", "applications", ["job_id"])
    op.drop_column("jobs", "fit_provisional")
    op.drop_column("jobs", "description_source")
    description_source.drop(op.get_bind(), checkfirst=True)
