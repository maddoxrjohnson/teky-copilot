"""copilot extension version: the version each paired extension last reported

Revision ID: 0027
Revises: 0026
Create Date: 2026-11-18
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0027"
down_revision: str | None = "0026"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "copilot_pairings", sa.Column("extension_version", sa.String(length=32), nullable=True)
    )


def downgrade() -> None:
    op.drop_column("copilot_pairings", "extension_version")
