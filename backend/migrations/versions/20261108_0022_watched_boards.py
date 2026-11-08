"""watched boards: which companies' job boards Teky polls, and when jobs were last seen on them

Revision ID: 0022
Revises: 0021
Create Date: 2026-11-08
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0022"
down_revision: str | None = "0021"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "companies",
        sa.Column("watched", sa.Boolean(), server_default=sa.text("false"), nullable=False),
    )
    op.add_column("companies", sa.Column("board_polled_at", sa.DateTime(timezone=True)))
    op.add_column(
        "companies",
        sa.Column("board_poll_failures", sa.Integer(), server_default="0", nullable=False),
    )
    op.add_column("companies", sa.Column("board_poll_error", sa.Text()))
    op.add_column("companies", sa.Column("watch_source", sa.String(20)))
    op.add_column("jobs", sa.Column("board_seen_at", sa.DateTime(timezone=True)))
    op.add_column(
        "jobs", sa.Column("board_missed_polls", sa.Integer(), server_default="0", nullable=False)
    )
    op.execute(
        "update companies set watched = true, watch_source = 'discovered' "
        "where ats_slug is not null and ats_provider is not null and ats_provider <> 'other'"
    )


def downgrade() -> None:
    op.drop_column("jobs", "board_missed_polls")
    op.drop_column("jobs", "board_seen_at")
    op.drop_column("companies", "watch_source")
    op.drop_column("companies", "board_poll_error")
    op.drop_column("companies", "board_poll_failures")
    op.drop_column("companies", "board_polled_at")
    op.drop_column("companies", "watched")
