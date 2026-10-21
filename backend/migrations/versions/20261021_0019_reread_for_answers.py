"""application mail: read again what was passed over before interviews were looked for

Revision ID: 0019
Revises: 0018
Create Date: 2026-10-21
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0019"
down_revision: str | None = "0018"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # The inbox pass now also reads "thank you for your application" confirmations and interview
    # invitations, so mail it found nothing in before gets one more read.
    op.execute("delete from ingested_emails where source = 'manual' and parsed_count = 0")


def downgrade() -> None:
    pass
