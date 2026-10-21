"""applying again: role keys, one in-flight application per job, applications sent outside Teky

Revision ID: 0017
Revises: 0016
Create Date: 2026-10-21
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0017"
down_revision: str | None = "0016"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

IN_FLIGHT = "status NOT IN ('submitted', 'rejected', 'withdrawn', 'failed')"
HOLDS_JOB = "status <> 'withdrawn' OR applied_at IS NOT NULL OR submitted_at IS NOT NULL"


def upgrade() -> None:
    op.execute("alter type application_channel add value if not exists 'outside'")

    op.add_column("jobs", sa.Column("role_key", sa.String(length=64), nullable=True))
    op.execute("update jobs set role_key = dedupe_key")
    op.alter_column("jobs", "role_key", nullable=False)
    op.create_index(op.f("ix_jobs_role_key"), "jobs", ["role_key"])

    op.drop_index("uq_applications_job_id", table_name="applications")
    op.create_index(
        "uq_applications_job_in_flight",
        "applications",
        ["job_id"],
        unique=True,
        postgresql_where=sa.text(IN_FLIGHT),
    )


def downgrade() -> None:
    # Fails while a job has a finished application and a newer one, as it should. Postgres can't
    # drop an enum value, so 'outside' stays on application_channel; nothing older writes it.
    op.drop_index("uq_applications_job_in_flight", table_name="applications")
    op.create_index(
        "uq_applications_job_id",
        "applications",
        ["job_id"],
        unique=True,
        postgresql_where=sa.text(HOLDS_JOB),
    )
    op.drop_index(op.f("ix_jobs_role_key"), table_name="jobs")
    op.drop_column("jobs", "role_key")
