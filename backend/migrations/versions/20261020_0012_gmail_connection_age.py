"""gmail connection age and expiry

Revision ID: 0012
Revises: 0011
Create Date: 2026-10-20
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0012"
down_revision: str | None = "0011"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("alter type notification_kind add value if not exists 'gmail_expiring'")
    op.add_column(
        "oauth_credentials",
        sa.Column(
            "connected_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
    )
    # The last save is the best guess at the consent for rows from before this was recorded;
    # a refresh moved updated_at too, so a reminder may come late but never early.
    op.execute("update oauth_credentials set connected_at = coalesce(updated_at, created_at)")
    op.add_column(
        "oauth_credentials", sa.Column("expired_at", sa.DateTime(timezone=True), nullable=True)
    )


def downgrade() -> None:
    op.drop_column("oauth_credentials", "expired_at")
    op.drop_column("oauth_credentials", "connected_at")
