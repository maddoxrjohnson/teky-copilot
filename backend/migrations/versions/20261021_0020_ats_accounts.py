"""ats accounts

Revision ID: 0020
Revises: 0019
Create Date: 2026-10-21
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import context, op
from sqlalchemy.dialects import postgresql

revision: str = "0020"
down_revision: str | None = "0019"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

ATS_PROVIDER = postgresql.ENUM(name="ats_provider", create_type=False)


def upgrade() -> None:
    op.create_table(
        "ats_accounts",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("tenant", sa.String(length=255), nullable=False),
        sa.Column("provider", ATS_PROVIDER, nullable=False),
        sa.Column("email", sa.String(length=320), nullable=False),
        sa.Column("encrypted_password", sa.LargeBinary(), nullable=False),
        sa.Column("verified_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_ats_accounts")),
        sa.UniqueConstraint("tenant", name=op.f("uq_ats_accounts_tenant")),
    )


def downgrade() -> None:
    # The table holds the only copy of each generated password, so losing it locks Teky (and
    # you) out of every Workday account it made.
    forced = context.get_x_argument(as_dictionary=True).get("drop_ats_accounts") == "1"
    if not forced and op.get_bind().scalar(sa.text("select exists (select from ats_accounts)")):
        raise RuntimeError(
            "ats_accounts holds the only copy of the ATS passwords Teky generated; note them from "
            "Settings first, then downgrade with `-x drop_ats_accounts=1`"
        )
    op.drop_table("ats_accounts")
