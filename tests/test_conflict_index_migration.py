"""Row 1150: the step that makes the conflict rail's index covering, on a store that has row 1149's index."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from tests._app_engine import app_sqlite_engine

_PATH = Path(__file__).resolve().parents[1] / "migrations" / "versions" / "f1150a7c2b9e_conflict_event_country_covering_index.py"


def _step():
    spec = importlib.util.spec_from_file_location("conflict_index_step", _PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _indexes(conn) -> set[str]:
    return {ix["name"] for ix in sa.inspect(conn).get_indexes("conflict_events")}


def _run(conn, fn):
    import alembic.op as op_module

    ops = Operations(MigrationContext.configure(conn))
    op_module._proxy = ops  # alembic's own proxy, as the migration runner installs it
    try:
        fn()
    finally:
        del op_module._proxy


def test_the_step_swaps_the_index_and_back(tmp_path):
    step = _step()
    eng = app_sqlite_engine(tmp_path / "s.db")
    with eng.begin() as conn:
        conn.exec_driver_sql("CREATE TABLE conflict_events (id INTEGER PRIMARY KEY, dataset TEXT, version TEXT, iso2 TEXT, "
                             "date_start TEXT, violence_type INTEGER, deaths_low INTEGER, deaths_best INTEGER, "
                             "deaths_high INTEGER)")
        conn.exec_driver_sql("CREATE INDEX ix_conflict_event_country ON conflict_events (dataset, version, iso2, date_start)")
        conn.exec_driver_sql("INSERT INTO conflict_events (dataset, version, iso2, date_start) VALUES ('ged', '26.1', 'FR', '2025-01-01')")
        _run(conn, step.upgrade)
        assert _indexes(conn) == {"ix_conflict_event_country_tally"}
        _run(conn, step.upgrade)  # guarded: a second pass (boot then restore chain) changes nothing
        assert _indexes(conn) == {"ix_conflict_event_country_tally"}
        _run(conn, step.downgrade)
        assert _indexes(conn) == {"ix_conflict_event_country"}
        assert conn.exec_driver_sql("SELECT count(*) FROM conflict_events").scalar() == 1


def test_the_step_does_nothing_without_the_table(tmp_path):
    step = _step()
    eng = app_sqlite_engine(tmp_path / "e.db")
    with eng.begin() as conn:
        _run(conn, step.upgrade)
        _run(conn, step.downgrade)
        assert "conflict_events" not in sa.inspect(conn).get_table_names()
