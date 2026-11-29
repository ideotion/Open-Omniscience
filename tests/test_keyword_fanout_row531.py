"""Row 531 (R870): the keyword fan-out line carries counts only, read from every keyword row.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
"""

from __future__ import annotations

import json

import pytest
from sqlalchemy.orm import sessionmaker

from src.database.models import Base, Keyword
from src.monitoring import keyword_fanout as kf
from tests._app_engine import app_sqlite_engine

#: Terms that must never leave the machine, and their languages.
_TERMS = {"zebra-secret": (["en", "fr", "de", "es"], [5, 1, 0, 2]), "alpha": (["en"], [100]), "beta": (["en", "ru"], [1, 1])}


@pytest.fixture()
def db():
    engine = app_sqlite_engine(":memory:", future=True, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    s = sessionmaker(bind=engine, future=True)()
    for term, (langs, counts) in _TERMS.items():
        for lang, n in zip(langs, counts, strict=True):
            s.add(Keyword(term=term, normalized_term=term, language=lang, frequency=0, is_entity=False, is_ngram=False,
                          ngram_size=1, extractor="baseline", mention_count=n, article_count=min(n, 1)))
    s.commit()
    return s


def test_the_line_counts_terms_rows_and_percentiles_plain_and_by_mentions(db):
    out = kf.keyword_fanout(db, import_running=False)
    assert out["terms"] == 3 and out["rows"] == 7 and out["sample"] == "every keyword row"
    # rows per term: alpha 1, beta 2, zebra 4 -> nearest rank over three terms
    assert out["rows_per_term"] == {"p50": 2, "p90": 4, "p99": 4, "max": 4}
    # by mentions: alpha weighs 100 (1 row), beta 2 (2 rows), zebra 8 (4 rows): 110 in all, alpha alone passes 50 and 90
    assert out["mentions"] == 110
    assert out["rows_per_term_by_mentions"] == {"p50": 1, "p90": 1, "p99": 4, "max": 4}
    assert out["mention_counters"] == "maintained"


def test_the_line_never_carries_a_term_or_a_language(db):
    wire = json.dumps(kf.keyword_fanout(db, import_running=False))
    for term, (langs, _c) in _TERMS.items():
        assert term not in wire
        for lang in langs:
            assert f'"{lang}"' not in wire


def test_not_read_during_an_import(db, monkeypatch):
    monkeypatch.setattr(kf, "_import_running", lambda: True)
    out = kf.keyword_fanout(db)
    assert out["not_read"] == "import_running" and "terms" not in out and "rows_per_term" not in out


def test_a_deadline_on_the_route_says_so_and_is_never_a_zero(db, monkeypatch):
    from src.database.maintenance import StatementTimeout

    class _Cut:
        def __init__(self, session, seconds=None):
            self.seconds = seconds

        def __enter__(self):
            raise StatementTimeout("cut")

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(kf, "statement_deadline", _Cut)
    out = kf.keyword_fanout(db, import_running=False, deadline_s=1.0)
    assert out["not_read"] == "statement_deadline"
    assert "terms" not in out and "rows_per_term" not in out and "mentions" not in out


def test_inside_the_archive_no_deadline_of_its_own_is_set(db, monkeypatch):
    def _never(*_a, **_k):
        raise AssertionError("the archive's member deadline governs; no nested deadline may replace it")

    monkeypatch.setattr(kf, "statement_deadline", _never)
    out = kf.keyword_fanout(db, import_running=False)
    assert out["terms"] == 3


def test_an_unreadable_import_state_is_not_read_never_taken_as_idle(db, monkeypatch):
    import src.backup.import_queue as iq

    def _boom():
        raise RuntimeError("queue unreadable")

    monkeypatch.setattr(iq, "get_import_queue", _boom)
    out = kf.keyword_fanout(db)
    assert out["not_read"] == "import_state_unknown" and "terms" not in out


def test_the_statement_walks_the_table_in_row_order():
    assert "NOT INDEXED" in str(kf._HIST_SQL)


def test_an_empty_store_has_no_percentile_rather_than_zero(db):
    db.query(Keyword).delete()
    db.commit()
    out = kf.keyword_fanout(db, import_running=False)
    assert out["terms"] == 0 and out["rows"] == 0
    assert out["rows_per_term"] == {"p50": None, "p90": None, "p99": None, "max": None}


def test_nearest_rank():
    assert kf.nearest_rank({1: 98, 2: 1, 30: 1}, 99) == 2
    assert kf.nearest_rank({1: 98, 2: 1, 30: 1}, 100) == 30
    assert kf.nearest_rank({}, 50) is None
    assert kf.nearest_rank({3: 0}, 50) is None


def test_the_route_is_a_field_data_export_and_a_bundle_member():
    from src.api.diagnostics import bundle

    assert bundle._DIAG_COVERAGE_MAP["/field-keyword-fanout"] == "keyword-fanout.json"
    from pathlib import Path

    assert '("keyword-fanout.json", lambda: _keyword_fanout(db))' in Path(bundle.__file__).read_text(encoding="utf-8")
