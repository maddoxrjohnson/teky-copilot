"""captcha status: an approved application whose submit hit a CAPTCHA

Revision ID: 0035
Revises: 0034
Create Date: 2026-12-10
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0035"
down_revision: str | None = "0034"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Placed so the type's order matches ApplicationStatus.
    op.execute(
        "alter type application_status add value if not exists 'captcha' after 'needs_human'"
    )


def downgrade() -> None:
    # Postgres can't drop an enum value, so 'captcha' stays on application_status; older code
    # doesn't know it, so those applications go back to needs_human.
    op.execute("update applications set status = 'needs_human' where status = 'captcha'")
