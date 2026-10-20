"""application outcomes

Revision ID: 0010
Revises: 0009
Create Date: 2026-10-20
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0010"
down_revision: str | None = "0009"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    postgresql.ENUM("none", "rejected", "interview", "offer", name="application_outcome").create(
        op.get_bind()
    )
    outcome = postgresql.ENUM(name="application_outcome", create_type=False)
    op.add_column(
        "applications",
        sa.Column("outcome", outcome, server_default="none", nullable=False),
    )
    op.add_column("applications", sa.Column("outcome_at", sa.DateTime(timezone=True)))


def downgrade() -> None:
    op.drop_column("applications", "outcome_at")
    op.drop_column("applications", "outcome")
    postgresql.ENUM(name="application_outcome").drop(op.get_bind())
