"""ats_accounts.password_reset_at and reset_failed_at, and the notification for a reset

Revision ID: 0031
Revises: 0030
Create Date: 2026-11-23
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0031"
down_revision: str | None = "0030"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("alter type notification_kind add value if not exists 'ats_password_reset'")
    op.add_column(
        "ats_accounts", sa.Column("password_reset_at", sa.DateTime(timezone=True), nullable=True)
    )
    op.add_column(
        "ats_accounts", sa.Column("reset_failed_at", sa.DateTime(timezone=True), nullable=True)
    )


def downgrade() -> None:
    op.drop_column("ats_accounts", "reset_failed_at")
    op.drop_column("ats_accounts", "password_reset_at")
