"""contact discovery

Revision ID: 0008
Revises: 0007
Create Date: 2026-10-20
"""

import re
import unicodedata
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0008"
down_revision: str | None = "0007"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

CONTACT_KIND = ("recruiter", "hiring_manager", "engineer", "alumni", "other")
EMAIL_STATUS = ("verified", "likely", "unverified", "invalid")

# A frozen copy of teky.domain.contacts.contact_key as of this revision, so old rows get the keys
# discovery computes for the same people, and later changes there can't alter this migration.
_NON_WORD = re.compile(r"[\W_]+")
_ACCENTS = re.compile("[\u0300-\u036f]")
_NAME_SUFFIXES = frozenset({"jr", "sr", "ii", "iii", "iv", "phd", "md", "mba", "cpa", "pe"})
_PARTICLES = frozenset(
    {"de", "del", "della", "la", "le", "da", "das", "do", "dos", "di", "du", "van", "von", "der"}
    | {"den", "ter", "ten", "st", "bin", "al"}
)


def _normalize(value: str) -> str:
    decomposed = unicodedata.normalize("NFKD", value.casefold())
    folded = unicodedata.normalize("NFC", _ACCENTS.sub("", decomposed)).casefold()
    return " ".join(_NON_WORD.sub(" ", folded).split())


def _contact_key(full_name: str) -> str:
    folded = unicodedata.normalize("NFKD", full_name)
    ascii_name = folded.encode("ascii", "ignore").decode().replace("'", "")
    words = [w for w in (_normalize(word).replace(" ", "") for word in ascii_name.split()) if w]
    while len(words) > 1 and words[-1] in _NAME_SUFFIXES:
        words.pop()
    words = [w for w in words if len(w) > 1 or w == words[0]]
    if len(words) < 2:
        return _normalize(full_name) or full_name.strip().casefold()
    last = words[-1]
    for word in reversed(words[1:-1]):
        if word not in _PARTICLES:
            break
        last = word + last
    return f"{words[0]} {last}"


def upgrade() -> None:
    bind = op.get_bind()
    postgresql.ENUM(*CONTACT_KIND, name="contact_kind").create(bind)
    postgresql.ENUM(*EMAIL_STATUS, name="email_status").create(bind)
    kind = postgresql.ENUM(name="contact_kind", create_type=False)
    status = postgresql.ENUM(name="email_status", create_type=False)

    op.add_column("contacts", sa.Column("normalized_name", sa.String(length=300)))
    op.add_column("contacts", sa.Column("team", sa.String(length=200)))
    op.add_column("contacts", sa.Column("kind", kind, server_default="other", nullable=False))
    op.add_column(
        "contacts", sa.Column("email_status", status, server_default="unverified", nullable=False)
    )
    op.add_column("contacts", sa.Column("email_confidence", sa.Float()))
    op.add_column("contacts", sa.Column("github_login", sa.String(length=100)))
    op.add_column("contacts", sa.Column("source_url", sa.Text()))
    op.add_column("contacts", sa.Column("notes", sa.Text()))
    op.add_column(
        "contacts",
        sa.Column(
            "discovered_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
    )
    op.add_column("contacts", sa.Column("edited_at", sa.DateTime(timezone=True)))

    # Same-named rows already at one company keep apart by id.
    rows = bind.execute(
        sa.text("select id, company_id, full_name from contacts order by created_at, id")
    )
    taken: set[tuple[object, str]] = set()
    for contact_id, company_id, full_name in rows.all():
        key = _contact_key(full_name)
        if (company_id, key) in taken:
            key = f"{key} {contact_id}"
        taken.add((company_id, key))
        bind.execute(
            sa.text("update contacts set normalized_name = :key where id = :id"),
            {"key": key, "id": contact_id},
        )
    op.alter_column("contacts", "normalized_name", nullable=False)
    op.create_unique_constraint(
        op.f("uq_contacts_company_id_normalized_name"),
        "contacts",
        ["company_id", "normalized_name"],
    )


def downgrade() -> None:
    op.drop_constraint(op.f("uq_contacts_company_id_normalized_name"), "contacts", type_="unique")
    for column in (
        "edited_at",
        "discovered_at",
        "notes",
        "source_url",
        "github_login",
        "email_confidence",
        "email_status",
        "kind",
        "team",
        "normalized_name",
    ):
        op.drop_column("contacts", column)
    bind = op.get_bind()
    postgresql.ENUM(name="email_status").drop(bind)
    postgresql.ENUM(name="contact_kind").drop(bind)
