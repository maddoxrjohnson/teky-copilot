"""ats_accounts.link_opened_at: when an emailed link was last opened, apart from verified_at

Revision ID: 0030
Revises: 0029
Create Date: 2026-11-23
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0030"
down_revision: str | None = "0029"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "ats_accounts", sa.Column("link_opened_at", sa.DateTime(timezone=True), nullable=True)
    )


def downgrade() -> None:
    op.drop_column("ats_accounts", "link_opened_at")
