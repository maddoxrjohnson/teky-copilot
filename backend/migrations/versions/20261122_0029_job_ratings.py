"""job_ratings: the verdict on a job, to check the scorer against

Revision ID: 0029
Revises: 0028
Create Date: 2026-11-22
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import context, op
from sqlalchemy.dialects import postgresql

revision: str = "0029"
down_revision: str | None = "0028"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

verdict = postgresql.ENUM("yes", "maybe", "no", name="rating_verdict", create_type=False)
source = postgresql.ENUM("manual", "applied", "dismissed", name="rating_source", create_type=False)


def upgrade() -> None:
    verdict.create(op.get_bind())
    source.create(op.get_bind())
    op.create_table(
        "job_ratings",
        sa.Column("job_id", sa.Uuid(), nullable=False),
        sa.Column("verdict", verdict, nullable=False),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("source", source, nullable=False),
        sa.Column("rated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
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
        sa.ForeignKeyConstraint(
            ["job_id"], ["jobs.id"], name=op.f("fk_job_ratings_job_id_jobs"), ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_job_ratings")),
        sa.UniqueConstraint("job_id", name=op.f("uq_job_ratings_job_id")),
    )


def downgrade() -> None:
    forced = context.get_x_argument(as_dictionary=True).get("drop_job_ratings") == "1"
    manual = sa.text("select exists (select from job_ratings where source = 'manual')")
    if not forced and op.get_bind().scalar(manual):
        raise RuntimeError(
            "job_ratings holds hand ratings that can't be rebuilt; back them up first, then "
            "downgrade with `-x drop_job_ratings=1`"
        )
    op.drop_table("job_ratings")
    source.drop(op.get_bind())
    verdict.drop(op.get_bind())
