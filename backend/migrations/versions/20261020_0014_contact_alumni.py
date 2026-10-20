"""contacts: whether they went to the user's school, apart from their role

Revision ID: 0014
Revises: 0013
Create Date: 2026-10-20
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0014"
down_revision: str | None = "0013"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "contacts",
        sa.Column("alumni", sa.Boolean(), server_default=sa.text("false"), nullable=False),
    )
    op.execute("UPDATE contacts SET alumni = true WHERE kind = 'alumni'")


def downgrade() -> None:
    op.drop_column("contacts", "alumni")
