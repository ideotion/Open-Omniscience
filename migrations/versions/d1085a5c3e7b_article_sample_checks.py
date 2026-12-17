"""article_sample_checks -- articles an import carried because a sample of their group matched (row 1085, R1041, R1054).

One new table, created empty and only where missing; no existing row is read or rewritten, so it costs the same on any store
(R1054). See ``ArticleSampleCheck`` in ``src/database/models.py``. An earlier release ignores the table; the stamp's own
``carried_from_batch`` (minus the batch id) still says the rows were carried, never analysed there.

GUARDED like the other steps: the boot path's ``create_all`` and the restore path's chain may either reach the table first.

Revision ID: d1085a5c3e7b
Revises: c3f7a1e9d5b2
Create Date: 2026-12-17

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "d1085a5c3e7b"
down_revision: str | None = "c3f7a1e9d5b2"
branch_labels: str | None = None
depends_on: str | None = None

_TABLE = "article_sample_checks"


def _tables() -> set[str]:
    return set(sa.inspect(op.get_bind()).get_table_names())


def upgrade() -> None:
    tables = _tables()
    if "articles" not in tables or _TABLE in tables:
        return
    op.create_table(
        _TABLE,
        sa.Column("article_id", sa.Integer(), sa.ForeignKey("articles.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("half", sa.String(length=4), primary_key=True),
        sa.Column("batch_id", sa.Integer(), nullable=False),
        sa.Column("engine_seen", sa.String(length=40), nullable=False),
        sa.Column("language", sa.String(length=10), nullable=False),
        sa.Column("sampled", sa.Integer(), nullable=False),
        sa.Column("group_articles", sa.Integer(), nullable=False),
        sa.Column("checked_at", sa.DateTime(), nullable=True),
    )


def downgrade() -> None:
    if _TABLE in _tables():
        op.drop_table(_TABLE)
