"""watches.last_seen_hashes -- the content hashes of the articles a watch's last firing kept (row 1248, R1117 option C).

A watch's "new since it last fired" counts articles whose id is above the watch's mark (row 1146). An article revised in
place (a Wikipedia page, a law, a hazard, a statistics series) keeps its id, so a revision never counted. One nullable
TEXT column holds, for the articles the last firing kept (at most 500, the same as ``last_seen_ids``), the stored
``Article.hash`` it saw, as JSON ``{"<article id>": "<hash>"}``; a kept article whose hash has changed counts as new once.

NULL -- every watch before this column -- compares nothing: the first watch pass that finds it NULL only records the
hashes, so the upgrade never fires a watch by itself. ``ADD COLUMN`` on SQLite edits the schema only: no row is rewritten,
nothing is back-filled, re-extracted or rebuilt, and no stage or indexer version moves (the import hold). Older versions
ignore the column.

GUARDED like the other watch step: the boot path's ``create_all`` or its self-heal may have added the column first.

Revision ID: b1248d3e5f7a
Revises: f1150a7c2b9e
Create Date: 2026-12-23

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "b1248d3e5f7a"
down_revision: str | None = "f1150a7c2b9e"
branch_labels: str | None = None
depends_on: str | None = None


def _columns() -> set[str] | None:
    insp = sa.inspect(op.get_bind())
    if "watches" not in insp.get_table_names():
        return None
    return {c["name"] for c in insp.get_columns("watches")}


def upgrade() -> None:
    cols = _columns()
    if cols is None or "last_seen_hashes" in cols:
        return
    with op.batch_alter_table("watches") as batch:
        batch.add_column(sa.Column("last_seen_hashes", sa.Text(), nullable=True))


def downgrade() -> None:
    cols = _columns()
    if cols is None or "last_seen_hashes" not in cols:
        return
    with op.batch_alter_table("watches") as batch:
        batch.drop_column("last_seen_hashes")
