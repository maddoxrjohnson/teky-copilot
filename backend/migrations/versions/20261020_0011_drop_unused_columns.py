"""drop unused columns

Revision ID: 0011
Revises: 0010
Create Date: 2026-10-20
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0011"
down_revision: str | None = "0010"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Answers live on prepared_forms. The embedding column was never filled, so it goes too,
    # along with pgvector, which only it needed. IF EXISTS: databases made after the column
    # left the initial schema never had it.
    op.drop_column("applications", "answers")
    op.execute("alter table jobs drop column if exists embedding")
    op.execute("drop extension if exists vector")


def downgrade() -> None:
    op.add_column(
        "applications",
        sa.Column(
            "answers",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default="{}",
            nullable=False,
        ),
    )
