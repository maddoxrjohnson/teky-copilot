"""question_meanings: which wordings of a form question mean the same thing

Revision ID: 0034
Revises: 0033
Create Date: 2026-12-09
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0034"
down_revision: str | None = "0033"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

meaning_decider = postgresql.ENUM(
    "exact", "model", "human", name="meaning_decider", create_type=False
)


def upgrade() -> None:
    meaning_decider.create(op.get_bind(), checkfirst=True)
    op.create_table(
        "question_meanings",
        sa.Column("wording", sa.Text(), nullable=False),
        sa.Column("group_id", sa.Uuid(), nullable=False),
        sa.Column("decided_by", meaning_decider, nullable=False),
        sa.Column("model", sa.String(length=100), nullable=True),
        sa.Column("prompt_version", sa.Integer(), nullable=True),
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
        sa.PrimaryKeyConstraint("wording"),
    )
    op.create_index("ix_question_meanings_group_id", "question_meanings", ["group_id"])


def downgrade() -> None:
    op.drop_index("ix_question_meanings_group_id", table_name="question_meanings")
    op.drop_table("question_meanings")
    meaning_decider.drop(op.get_bind(), checkfirst=True)
