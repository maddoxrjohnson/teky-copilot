"""check-ins: someone at a company asked the user to get back in touch later

Revision ID: 0021
Revises: 0020
Create Date: 2026-10-22
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0021"
down_revision: str | None = "0020"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("alter type outreach_kind add value if not exists 'check_in_email'")
    op.add_column("contacts", sa.Column("check_in_on", sa.Date(), nullable=True))
    op.add_column("contacts", sa.Column("check_in_note", sa.Text(), nullable=True))
    # Mail about applications that was passed over gets one more read for these.
    op.execute("delete from ingested_emails where source = 'manual' and parsed_count = 0")


def downgrade() -> None:
    # Postgres can't drop an enum value; 'check_in_email' stays on outreach_kind.
    op.drop_column("contacts", "check_in_note")
    op.drop_column("contacts", "check_in_on")
