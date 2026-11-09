"""icims, successfactors, taleo and oracle as ats providers and job sources

Revision ID: 0024
Revises: 0023
Create Date: 2026-11-08
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0024"
down_revision: str | None = "0023"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

NEW = ("icims", "successfactors", "taleo", "oracle")
OLD_PROVIDERS = ("greenhouse", "lever", "ashby", "workday", "smartrecruiters", "other")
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
)
PROVIDER_COLUMNS = (
    ("companies", "ats_provider"),
    ("jobs", "ats_provider"),
    ("ats_accounts", "provider"),
)
SOURCE_COLUMNS = (("job_sources", "source"), ("ingested_emails", "source"))


def upgrade() -> None:
    for label in NEW:
        op.execute(f"alter type ats_provider add value if not exists '{label}'")
        op.execute(f"alter type job_source add value if not exists '{label}'")


def _rebuild(name: str, labels: Sequence[str], columns: Sequence[tuple[str, str]]) -> None:
    # Postgres can't drop an enum value, so the type is rebuilt without them.
    op.execute(f"alter type {name} rename to {name}_old")
    listed = ", ".join(f"'{label}'" for label in labels)
    op.execute(f"create type {name} as enum ({listed})")
    for table, column in columns:
        op.execute(
            f"alter table {table} alter column {column} type {name} using {column}::text::{name}"
        )
    op.execute(f"drop type {name}_old")


def downgrade() -> None:
    new = ", ".join(f"'{label}'" for label in NEW)
    # Boards on these ATSes become unknown ones; the jobs stay, with whatever else saw them.
    for table, column in PROVIDER_COLUMNS:
        op.execute(f"update {table} set {column} = 'other' where {column}::text in ({new})")
    op.execute(f"delete from job_sources where source::text in ({new})")
    op.execute(f"update ingested_emails set source = null where source::text in ({new})")
    _rebuild("ats_provider", OLD_PROVIDERS, PROVIDER_COLUMNS)
    _rebuild("job_source", OLD_SOURCES, SOURCE_COLUMNS)
