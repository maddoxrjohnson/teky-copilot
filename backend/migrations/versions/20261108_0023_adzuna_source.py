"""adzuna as a job source

Revision ID: 0023
Revises: 0022
Create Date: 2026-11-08
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0023"
down_revision: str | None = "0022"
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
)


def upgrade() -> None:
    op.execute("alter type job_source add value if not exists 'adzuna'")


def downgrade() -> None:
    # Postgres can't drop an enum value, so the type is rebuilt without it. Adzuna's sightings
    # go; the jobs themselves stay, with whatever other sources saw them.
    # A job only Adzuna saw, with only its redirect to apply through, is closed first: code
    # from before this revision would open that link.
    op.execute(
        """
        update jobs set closed_at = now()
        where closed_at is null
          and '.' || lower(substring(apply_url from '^https?://([^/?#:]+)')) || '.'
              like '%.adzuna.%'
          and exists (select 1 from job_sources s where s.job_id = jobs.id)
          and not exists (
            select 1 from job_sources s where s.job_id = jobs.id and s.source <> 'adzuna'
          )
        """
    )
    op.execute("delete from job_sources where source = 'adzuna'")
    op.execute("update ingested_emails set source = null where source = 'adzuna'")
    op.execute("alter type job_source rename to job_source_old")
    labels = ", ".join(f"'{label}'" for label in OLD_SOURCES)
    op.execute(f"create type job_source as enum ({labels})")
    for table in ("job_sources", "ingested_emails"):
        op.execute(
            f"alter table {table} alter column source type job_source "
            "using source::text::job_source"
        )
    op.execute("drop type job_source_old")
