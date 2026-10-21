"""application mail: read again what was passed over before rejections were looked for

Revision ID: 0018
Revises: 0017
Create Date: 2026-10-21
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0018"
down_revision: str | None = "0017"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Mail the inbox import read and found nothing in was only checked for confirmations; some
    # of it is rejections. Forgetting it lets the next runs read it again, fifty at a time.
    op.execute("delete from ingested_emails where source = 'manual' and parsed_count = 0")


def downgrade() -> None:
    pass
