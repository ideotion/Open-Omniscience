"""law_text_returns -- a tracked law that went back to a text it had before (row 1531).

One row per return: the law, when the app read it, the stored text it went back to, the one it left, and the size difference.
No text is copied. ``law_revisions`` cannot hold this, because it keeps one row per text of a law. Additive and made empty:
nothing is read, rebuilt or re-indexed on update, and returns from before it are not known. A restore carries it
(``src.backup.merge._merge_law_text_returns``).

GUARDED like the other table steps: the boot path's ``create_all`` may have built it first.

Revision ID: a1531b7d4e92
Revises: f1150a7c2b9e
Create Date: 2026-12-25

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "a1531b7d4e92"
down_revision: str | None = "f1150a7c2b9e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "law_text_returns"


def _tables() -> set[str]:
    return set(sa.inspect(op.get_bind()).get_table_names())


def upgrade() -> None:
    if _TABLE in _tables():
        return
    op.create_table(
        _TABLE,
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("document_id", sa.Integer(), nullable=False),
        sa.Column("observed_at", sa.DateTime(), nullable=False),
        sa.Column("revision_id", sa.Integer(), nullable=False),
        sa.Column("from_revision_id", sa.Integer(), nullable=True),
        sa.Column("delta_bytes", sa.Integer(), nullable=True),
        sa.Column("flag_reasons", sa.String(length=500), nullable=True),
        sa.ForeignKeyConstraint(["document_id"], ["law_documents.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["revision_id"], ["law_revisions.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["from_revision_id"], ["law_revisions.id"], ondelete="SET NULL"),
    )
    op.create_index("ix_lawret_doc_time", _TABLE, ["document_id", "observed_at"], unique=True)
    op.create_index("ix_law_text_returns_revision_id", _TABLE, ["revision_id"])
    op.create_index("ix_law_text_returns_from_revision_id", _TABLE, ["from_revision_id"])


def downgrade() -> None:
    if _TABLE in _tables():
        op.drop_index("ix_law_text_returns_from_revision_id", table_name=_TABLE)
        op.drop_index("ix_law_text_returns_revision_id", table_name=_TABLE)
        op.drop_index("ix_lawret_doc_time", table_name=_TABLE)
        op.drop_table(_TABLE)
