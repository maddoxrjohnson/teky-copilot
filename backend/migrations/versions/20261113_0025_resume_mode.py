"""resume mode: an application can attach the uploaded PDF as it is instead of a tailored one

Revision ID: 0025
Revises: 0024
Create Date: 2026-11-13
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0025"
down_revision: str | None = "0024"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

resume_mode = postgresql.ENUM("as_is", "tailored", name="resume_mode", create_type=False)


def upgrade() -> None:
    resume_mode.create(op.get_bind(), checkfirst=True)
    op.add_column("applications", sa.Column("resume_mode", resume_mode))
    op.add_column(
        "resume_versions",
        sa.Column("original", sa.Boolean(), server_default=sa.text("false"), nullable=False),
    )


def downgrade() -> None:
    op.drop_column("resume_versions", "original")
    op.drop_column("applications", "resume_mode")
    resume_mode.drop(op.get_bind(), checkfirst=True)
