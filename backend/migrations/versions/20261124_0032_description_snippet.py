"""description_source 'snippet': Adzuna's truncated teaser, which never counts as a description

Revision ID: 0032
Revises: 0031
Create Date: 2026-11-24
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0032"
down_revision: str | None = "0031"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Postgres won't use a new enum value in the transaction that adds it.
    with op.get_context().autocommit_block():
        op.execute("alter type description_source add value if not exists 'snippet'")
    # Text kept. Rows already scored keep that score, now marked provisional, and are rescored
    # once a real description arrives; only unscored rows get a provisional score on the next pass.
    op.execute(
        """
        update jobs j set description_source = 'snippet', fit_provisional = true
        where j.description_source = 'alert'
          and j.ats_job_id is null
          and length(j.description) <= 500
          and right(rtrim(j.description), 1) = '…'
          and exists (select 1 from job_sources s where s.job_id = j.id and s.source = 'adzuna')
          and not exists (
            select 1 from events e
            where e.entity_type = 'job' and e.entity_id = j.id
              and e.kind = 'fit_scored' and e.payload ? 'rejected'
          )
          and not exists (select 1 from applications a where a.job_id = j.id)
        """
    )


def downgrade() -> None:
    # Postgres can't drop an enum value, so 'snippet' stays on description_source; nothing older
    # writes it. fit_provisional stays true: older code rescores provisional rows it sees as
    # described, which clears the flag.
    op.execute("update jobs set description_source = 'alert' where description_source = 'snippet'")
