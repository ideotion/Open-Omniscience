"""Row 479 (R773): the backup export dialog never calls an unchecked candidate a source.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

The breakdown counted every Source row as "sources". It now splits them with the Database panel's own two clauses
(``counted_source_clause`` / ``unchecked_candidate_clause``), and the rows that are neither (refused or switched
off, never collected from) are their own figure, so the parts always add up to the row total. The export itself is
unchanged: every row is still in the backup.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import sessionmaker

from src.backup import inventory as inv
from src.catalog.qualification import STATUS_DISQUALIFIED, STATUS_QUALIFIED, STATUS_UNQUALIFIED
from src.catalog.source_standing import counted_source_clause, unchecked_candidate_clause
from src.database.models import Article, Base, Source
from tests._app_engine import app_sqlite_engine

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture()
def db():
    engine = app_sqlite_engine(":memory:", future=True, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, future=True)()


def _src(db, name, *, status, enabled):
    s = Source(name=name, domain=f"{name}.test", status=status, enabled=enabled)
    db.add(s)
    db.flush()
    return s


def _seed(db):
    collected = _src(db, "collected", status=STATUS_UNQUALIFIED, enabled=False)   # source: has an article
    _src(db, "live", status=STATUS_QUALIFIED, enabled=True)                          # source: may collect now
    _src(db, "found", status=STATUS_UNQUALIFIED, enabled=False)                      # candidate not yet checked
    _src(db, "refused", status=STATUS_DISQUALIFIED, enabled=True)                    # neither
    _src(db, "off", status=STATUS_QUALIFIED, enabled=False)                          # neither
    db.add(Article(url="https://collected.test/1", canonical_url="https://collected.test/1", source_id=collected.id,
                   title="T", content="x", hash="h1", language="en"))
    db.commit()


def test_the_parts_add_up_to_every_source_row(db, monkeypatch):
    monkeypatch.setattr(inv, "_blob_totals", lambda: {})
    monkeypatch.setattr(inv, "_db_bytes", lambda: 1)
    _seed(db)
    b = inv.backup_inventory(db)["corpus"]["breakdown"]
    assert (b["sources_counted"], b["candidates_not_checked"], b["sources_other"]) == (2, 1, 2)
    total = db.execute(select(func.count()).select_from(Source)).scalar()
    assert b["sources"] == total == b["sources_counted"] + b["candidates_not_checked"] + b["sources_other"]


def test_the_split_is_the_database_panels_own(db, monkeypatch):
    """Same clauses as src/api/database.py, so the dialog and Settings cannot disagree."""
    monkeypatch.setattr(inv, "_blob_totals", lambda: {})
    monkeypatch.setattr(inv, "_db_bytes", lambda: 1)
    _seed(db)
    b = inv.backup_inventory(db)["corpus"]["breakdown"]
    n = lambda c: db.execute(select(func.count()).select_from(Source).where(c)).scalar()  # noqa: E731
    assert b["sources_counted"] == n(counted_source_clause())
    assert b["candidates_not_checked"] == n(unchecked_candidate_clause())
    db_api = (ROOT / "src" / "api" / "database.py").read_text(encoding="utf-8")
    assert "unchecked_candidate_clause()" in db_api and "counted_source_clause()" in db_api


def test_the_dialog_shows_the_counted_figure_and_names_the_rest():
    src = (ROOT / "src" / "static" / "app-backup.js").read_text(encoding="utf-8")
    assert re.search(r'const srcN = \(typeof b\.sources_counted === "number"\) \? b\.sources_counted : \(b\.sources \|\| 0\);', src)
    assert 'tf("{n} sources", { n: fmtNum(srcN, 0) })' in src
    assert 'ooLabelText(t("candidates not yet checked"), fmtNum(b.candidates_not_checked, 0))' in src
    assert 'ooLabelText(t("refused or switched off, never collected from"), fmtNum(b.sources_other, 0))' in src
    assert "fmtNum(b.sources || 0, 0)" not in src, "the row total is no longer shown as the sources figure"
