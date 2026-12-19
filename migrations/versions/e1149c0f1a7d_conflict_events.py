"""conflict_events + conflict_datasets -- UCDP's event data, fetched or imported on the person's click (row 1149, 0.8 row A).

Two new tables, created empty and only where missing; no existing row is read or rewritten, so the step costs the same on any
store and forces no re-extraction or index rebuild. See ``ConflictDataset`` and ``ConflictEvent`` in ``src/database/models.py``.
An earlier release ignores both tables; a DOWNGRADE through this step drops them (the rows are public, re-fetchable data).

GUARDED like the other steps: the boot path's ``create_all`` and the restore path's chain may either reach the tables first.

Revision ID: e1149c0f1a7d
Revises: d1085a5c3e7b
Create Date: 2026-12-18

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "e1149c0f1a7d"
down_revision: str | None = "d1085a5c3e7b"
branch_labels: str | None = None
depends_on: str | None = None


def _tables() -> set[str]:
    return set(sa.inspect(op.get_bind()).get_table_names())


def upgrade() -> None:
    tables = _tables()
    if "articles" not in tables:
        return
    if "conflict_datasets" not in tables:
        op.create_table(
            "conflict_datasets",
            sa.Column("dataset", sa.String(length=16), primary_key=True),
            sa.Column("version", sa.String(length=16), nullable=False),
            sa.Column("origin", sa.String(length=8), nullable=False),
            sa.Column("loaded_at", sa.DateTime(), nullable=True),
            sa.Column("events", sa.Integer(), nullable=False),
            sa.Column("tally_json", sa.Text(), nullable=True),
            sa.Column("replaced_version", sa.String(length=16), nullable=True),
            sa.Column("replaced_events", sa.Integer(), nullable=True),
            sa.Column("attribution", sa.Text(), nullable=False),
        )
    if "conflict_events" not in tables:
        op.create_table(
            "conflict_events",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("dataset", sa.String(length=16), nullable=False),
            sa.Column("version", sa.String(length=16), nullable=False),
            sa.Column("event_id", sa.Integer(), nullable=False),
            sa.Column("violence_type", sa.Integer(), nullable=True),
            sa.Column("conflict_id", sa.Integer(), nullable=True),
            sa.Column("conflict_name", sa.String(length=300), nullable=True),
            sa.Column("dyad_name", sa.String(length=300), nullable=True),
            sa.Column("side_a", sa.String(length=300), nullable=True),
            sa.Column("side_b", sa.String(length=300), nullable=True),
            sa.Column("country", sa.String(length=120), nullable=True),
            sa.Column("country_gw", sa.Integer(), nullable=True),
            sa.Column("iso2", sa.String(length=2), nullable=True),
            sa.Column("region", sa.String(length=60), nullable=True),
            sa.Column("adm_1", sa.String(length=200), nullable=True),
            sa.Column("adm_2", sa.String(length=200), nullable=True),
            sa.Column("where_description", sa.String(length=500), nullable=True),
            sa.Column("where_prec", sa.Integer(), nullable=True),
            sa.Column("event_clarity", sa.Integer(), nullable=True),
            sa.Column("date_start", sa.String(length=10), nullable=True),
            sa.Column("date_end", sa.String(length=10), nullable=True),
            sa.Column("date_prec", sa.Integer(), nullable=True),
            sa.Column("latitude", sa.Float(), nullable=True),
            sa.Column("longitude", sa.Float(), nullable=True),
            sa.Column("deaths_low", sa.Integer(), nullable=True),
            sa.Column("deaths_best", sa.Integer(), nullable=True),
            sa.Column("deaths_high", sa.Integer(), nullable=True),
            sa.Column("deaths_a", sa.Integer(), nullable=True),
            sa.Column("deaths_b", sa.Integer(), nullable=True),
            sa.Column("deaths_civilians", sa.Integer(), nullable=True),
            sa.Column("deaths_unknown", sa.Integer(), nullable=True),
            sa.Column("number_of_sources", sa.Integer(), nullable=True),
            sa.Column("source_original", sa.String(length=500), nullable=True),
            sa.UniqueConstraint("dataset", "version", "event_id", name="uq_conflict_event"),
        )
        op.create_index("ix_conflict_event_country", "conflict_events", ["dataset", "version", "iso2", "date_start"])


def downgrade() -> None:
    tables = _tables()
    if "conflict_events" in tables:
        op.drop_index("ix_conflict_event_country", table_name="conflict_events")
        op.drop_table("conflict_events")
    if "conflict_datasets" in tables:
        op.drop_table("conflict_datasets")
