"""The conflict rail's index: make the per-country read covering (row 1150, S08-01 S2).

The country dossier's conflict rail asks, per dataset, for the events of one release with one country code: how many, the
three death sums, how many carry no death figure, the first and last date and the count per type of violence. The index of
row 1149 covered the filter only (dataset, version, iso2, date_start), so every matching event cost a row lookup. Measured on
a scratch store with 3 M events, 318 k of them for one country: the summary read took 0.7-1.4 s warm and the type count up
to 9 s cold. With the death and violence-type columns IN the index the same reads are covering: 0.04-0.06 s.

THE OLD INDEX IS DROPPED: the new one starts with the same four columns, so it serves every read the old one served
(the newest-first list included). Keeping both would only charge the load twice per event.

The table is new in 0.8 and holds only what the person loaded, so building the index costs at most one pass over that
release; no article, keyword or other table is touched, nothing is re-extracted and no stage or indexer version moves.

GUARDED like the other steps: the boot path's ``create_all`` and the restore path's chain may either reach the table first.

Revision ID: f1150a7c2b9e
Revises: e1149c0f1a7d
Create Date: 2026-12-18

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "f1150a7c2b9e"
down_revision: str | None = "e1149c0f1a7d"
branch_labels: str | None = None
depends_on: str | None = None

_TABLE = "conflict_events"
_NEW = "ix_conflict_event_country_tally"
_OLD = "ix_conflict_event_country"
_NEW_COLUMNS = ["dataset", "version", "iso2", "date_start", "violence_type", "deaths_low", "deaths_best", "deaths_high"]
_OLD_COLUMNS = ["dataset", "version", "iso2", "date_start"]


def _indexes() -> set[str] | None:
    inspector = sa.inspect(op.get_bind())
    if _TABLE not in inspector.get_table_names():
        return None
    return {ix["name"] for ix in inspector.get_indexes(_TABLE)}


def upgrade() -> None:
    have = _indexes()
    if have is None:
        return
    if _NEW not in have:
        op.create_index(_NEW, _TABLE, _NEW_COLUMNS)
    if _OLD in have:
        op.drop_index(_OLD, table_name=_TABLE)


def downgrade() -> None:
    have = _indexes()
    if have is None:
        return
    if _OLD not in have:
        op.create_index(_OLD, _TABLE, _OLD_COLUMNS)
    if _NEW in have:
        op.drop_index(_NEW, table_name=_TABLE)
