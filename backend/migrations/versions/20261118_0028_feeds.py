"""feeds: public job lists as a job source, and where each was last read up to

Revision ID: 0028
Revises: 0027
Create Date: 2026-11-18
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0028"
down_revision: str | None = "0027"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

OLD_SOURCES = (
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
    "adzuna",
    "icims",
    "successfactors",
    "taleo",
    "oracle",
)
SOURCE_COLUMNS = (("job_sources", "source"), ("ingested_emails", "source"))


def upgrade() -> None:
    op.execute("alter type job_source add value if not exists 'aggregator'")
    op.create_table(
        "feed_cursors",
        sa.Column("name", sa.String(length=50), nullable=False),
        sa.Column("last_run_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "cursor",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default="{}",
            nullable=False,
        ),
        sa.Column("failures", sa.Integer(), server_default="0", nullable=False),
        sa.Column("error", sa.Text(), nullable=True),
        sa.PrimaryKeyConstraint("name", name=op.f("pk_feed_cursors")),
    )


def downgrade() -> None:
    op.drop_table("feed_cursors")
    # A job only a feed saw, not yet linked to its ATS listing, is closed first: code from
    # before this revision would open its link even when it isn't on an ATS.
    op.execute(
        """
        update jobs set closed_at = now()
        where closed_at is null
          and ats_job_id is null
          and exists (select 1 from job_sources s where s.job_id = jobs.id)
          and not exists (
            select 1 from job_sources s where s.job_id = jobs.id and s.source <> 'aggregator'
          )
        """
    )
    op.execute("delete from job_sources where source = 'aggregator'")
    op.execute("update ingested_emails set source = null where source = 'aggregator'")
    # Postgres can't drop an enum value, so the type is rebuilt without it.
    op.execute("alter type job_source rename to job_source_old")
    labels = ", ".join(f"'{label}'" for label in OLD_SOURCES)
    op.execute(f"create type job_source as enum ({labels})")
    for table, column in SOURCE_COLUMNS:
        op.execute(
            f"alter table {table} alter column {column} type job_source "
            f"using {column}::text::job_source"
        )
    op.execute("drop type job_source_old")
