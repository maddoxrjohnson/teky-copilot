"""outreach drafting, sending and reply tracking

Revision ID: 0009
Revises: 0008
Create Date: 2026-10-20
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0009"
down_revision: str | None = "0008"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

OUTREACH_KIND = (
    "recruiter_email",
    "hiring_manager_email",
    "alumni_email",
    "linkedin_connection_note",
    "linkedin_message",
    "follow_up_email",
)
# Placed so the type's order matches OutreachStatus.
NEW_STATUSES = (
    ("sending", "before", "sent"),
    ("replied", "after", "sent"),
    ("bounced", "after", "replied"),
    ("cancelled", "after", "rejected"),
)
NEW_NOTIFICATIONS = ("outreach_reply", "outreach_attention")


def timestamp(name: str) -> sa.Column[sa.DateTime]:
    return sa.Column(name, sa.DateTime(timezone=True), nullable=True)


def upgrade() -> None:
    for value, where, neighbour in NEW_STATUSES:
        op.execute(
            f"alter type outreach_status add value if not exists '{value}' {where} '{neighbour}'"
        )
    for value in NEW_NOTIFICATIONS:
        op.execute(f"alter type notification_kind add value if not exists '{value}'")
    postgresql.ENUM(*OUTREACH_KIND, name="outreach_kind").create(op.get_bind())
    kind = postgresql.ENUM(name="outreach_kind", create_type=False)

    op.add_column("outreach_drafts", sa.Column("kind", kind, nullable=True))
    op.add_column("outreach_drafts", sa.Column("to_email", sa.String(length=320)))
    op.add_column("outreach_drafts", sa.Column("to_name", sa.String(length=300)))
    op.add_column(
        "outreach_drafts",
        sa.Column("fact_ids", postgresql.ARRAY(sa.String()), server_default="{}", nullable=False),
    )
    op.add_column(
        "outreach_drafts",
        sa.Column("violations", postgresql.JSONB(), server_default="[]", nullable=False),
    )
    op.add_column("outreach_drafts", sa.Column("follow_up_of_id", sa.Uuid(), nullable=True))
    op.create_foreign_key(
        op.f("fk_outreach_drafts_follow_up_of_id_outreach_drafts"),
        "outreach_drafts",
        "outreach_drafts",
        ["follow_up_of_id"],
        ["id"],
    )
    op.create_unique_constraint(
        op.f("uq_outreach_drafts_follow_up_of_id"), "outreach_drafts", ["follow_up_of_id"]
    )
    op.add_column("outreach_drafts", timestamp("send_claimed_at"))
    op.add_column("outreach_drafts", sa.Column("gmail_message_id", sa.String(length=64)))
    op.add_column("outreach_drafts", sa.Column("gmail_thread_id", sa.String(length=64)))
    op.create_index(
        op.f("ix_outreach_drafts_gmail_thread_id"), "outreach_drafts", ["gmail_thread_id"]
    )
    op.add_column("outreach_drafts", sa.Column("rfc_message_id", sa.Text()))
    op.add_column("outreach_drafts", timestamp("thread_checked_at"))
    op.add_column("outreach_drafts", timestamp("replied_at"))
    op.add_column("outreach_drafts", timestamp("bounced_at"))
    op.add_column("outreach_drafts", sa.Column("failure_reason", sa.Text()))
    op.add_column("contacts", timestamp("replied_at"))
    op.add_column("applications", timestamp("outreach_suggested_at"))
    # Only applications approved from now on get suggestions, not the whole backlog.
    op.execute(
        "update applications set outreach_suggested_at = now() "
        "where status in ('approved', 'submitting', 'submitted')"
    )


def downgrade() -> None:
    op.drop_column("applications", "outreach_suggested_at")
    op.drop_column("contacts", "replied_at")
    op.drop_index(op.f("ix_outreach_drafts_gmail_thread_id"), table_name="outreach_drafts")
    op.drop_constraint(
        op.f("uq_outreach_drafts_follow_up_of_id"), "outreach_drafts", type_="unique"
    )
    op.drop_constraint(
        op.f("fk_outreach_drafts_follow_up_of_id_outreach_drafts"),
        "outreach_drafts",
        type_="foreignkey",
    )
    for column in (
        "failure_reason",
        "bounced_at",
        "replied_at",
        "thread_checked_at",
        "rfc_message_id",
        "gmail_thread_id",
        "gmail_message_id",
        "send_claimed_at",
        "follow_up_of_id",
        "violations",
        "fact_ids",
        "to_name",
        "to_email",
        "kind",
    ):
        op.drop_column("outreach_drafts", column)
    postgresql.ENUM(name="outreach_kind").drop(op.get_bind())
    # Postgres can't drop enum values; rows using them are moved back to ones that predate them.
    op.execute("update outreach_drafts set status = 'failed' where status = 'sending'")
    op.execute("update outreach_drafts set status = 'sent' where status in ('replied', 'bounced')")
    op.execute("update outreach_drafts set status = 'rejected' where status = 'cancelled'")
