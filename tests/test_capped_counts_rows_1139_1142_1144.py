"""Rows 1139, 1142 and 1144 (R1077 (1), the row 1134 sweep's items 5, 8 and 10): three figures counted the ranked search
list, which stops at ``fts._MAX_CANDIDATES`` (20k), as if it were every match, with no mark. Each now counts every match,
unranked and uncapped (R864 (2)), aggregated in SQL so no id list is held. The cap is shrunk here so a handful of articles stands in for a broad query.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from src.database import fts as fts_mod
from src.database.fts import ensure_fts
from src.database.models import Article, Base, CommodityPrice, ScreeningPending, Source
from tests._app_engine import app_sqlite_engine

_CAP = 2  # the stand-in for the 20k cap
_N = 5  # matching articles, more than the cap


def _session():
    eng = app_sqlite_engine(":memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool, future=True)
    Base.metadata.create_all(eng)
    ensure_fts(eng)
    s = sessionmaker(bind=eng, future=True)()
    s.add(Source(id=1, name="Wire", domain="wire.test"))
    for i in range(1, _N + 1):
        s.add(Article(
            id=i, url=f"https://wire.test/{i}", canonical_url=f"https://wire.test/{i}", source_id=1, title=f"t{i}",
            content="election policy debate news", hash=f"{i:064d}",
            published_at=datetime(2026, 6, i, tzinfo=UTC),
        ))
    s.add(Article(  # matches too, but quarantined: no figure may count it
        id=_N + 1, url="https://wire.test/q", canonical_url="https://wire.test/q", source_id=1, title="tq",
        content="election policy debate news", hash=f"{_N + 1:064d}", published_at=datetime(2026, 6, 20, tzinfo=UTC),
        quarantined=True,
    ))
    s.commit()
    return s


def _capped(real):
    """``search_ids`` with the default limit shrunk to the stand-in cap; an explicit limit (``-1``: none) is kept."""

    def search(session, query, limit=_CAP, **k):
        return real(session, query, limit, **k)

    return search


def test_framing_total_is_every_match_not_the_ranked_list(monkeypatch):
    pytest.importorskip("vaderSentiment")
    import src.api.framing as fr

    monkeypatch.setattr(fr, "search_ids", _capped(fts_mod.search_ids))
    monkeypatch.setattr(fr, "MAX_CANDIDATES", _CAP)
    s = _session()
    s.add(ScreeningPending(article_id=_N))
    s.commit()
    out = fr.framing(query="election", limit=200, db=s)
    assert out["total_n"] == _N - 1 and out["not_counted_yet"] == 1, out
    assert out["analyzed_n"] == _CAP and out["capped"] is True  # the articles compared stay the ranked list's


@pytest.mark.parametrize("plan", ["rows", "index"])
def test_commodity_correlation_counts_every_matching_day(monkeypatch, plan):
    pytest.importorskip("scipy", reason="the commodity router needs the [analysis] extra")
    import src.api.commodity as com

    if plan == "index":  # the published_at index walk a broad query takes; the same rows as reading each match's row
        monkeypatch.setattr(com, "INDEX_FORM_MIN_IDS", 0)
    chosen: list[bool] = []
    real_many = com._many_for_the_store
    monkeypatch.setattr(com, "_many_for_the_store", lambda db, n: chosen.append(real_many(db, n)) or chosen[-1])

    s = _session()
    for d in range(10):
        s.add(CommodityPrice(symbol="Nd", observed_on=date(2026, 6, 1) + timedelta(days=d), price=100.0 + d * d,
                             currency="USD", unit="kg"))
    s.commit()
    seen: list[int] = []
    real = com.correlate_price_with_counts

    def spy(points, counts, **k):
        seen.append(sum(counts.values()))
        return real(points, counts, **k)

    monkeypatch.setattr(com, "search_ids", _capped(fts_mod.search_ids), raising=False)  # the ranked list, if read
    monkeypatch.setattr(com, "correlate_price_with_counts", spy)
    s.add(ScreeningPending(article_id=_N))  # still queued for screening: left out of the counts and said
    s.get(Article, 1).published_at = None  # undated: not in the daily counts, said in the undated block
    s.commit()
    out = com.correlation("Nd", query="election", method="pearson", db=s)
    assert seen == [_N - 2]
    assert out["not_counted_yet"] == 1
    assert out["undated"]["n"] == 1, out["undated"]
    assert chosen == [plan == "index"]


def test_commodity_correlation_without_the_date_index_reads_the_rows(monkeypatch):
    """INDEXED BY fails a statement whose index is gone, so a missing index takes the row plan."""
    pytest.importorskip("scipy", reason="the commodity router needs the [analysis] extra")
    from sqlalchemy import text

    import src.api.commodity as com

    monkeypatch.setattr(com, "INDEX_FORM_MIN_IDS", 0)
    s = _session()
    s.execute(text("DROP INDEX idx_article_published_at"))
    s.add(CommodityPrice(symbol="Nd", observed_on=date(2026, 6, 1), price=1.0, currency="USD", unit="kg"))
    s.commit()
    assert com._many_for_the_store(s, _N) is False
    out = com.correlation("Nd", query="election", method="pearson", db=s)
    assert out["not_counted_yet"] == 0 and out["undated"]["n"] == 0, out


def test_commodity_correlation_past_the_deadline_is_a_503(monkeypatch):
    pytest.importorskip("scipy", reason="the commodity router needs the [analysis] extra")
    from contextlib import contextmanager

    from fastapi import HTTPException

    import src.api.commodity as com
    from src.database.maintenance import StatementTimeout

    @contextmanager
    def expired(_db):
        raise StatementTimeout("the statement ran past its deadline")
        yield

    monkeypatch.setattr(com, "statement_deadline", expired)
    s = _session()
    s.add(CommodityPrice(symbol="Nd", observed_on=date(2026, 6, 1), price=1.0, currency="USD", unit="kg"))
    s.commit()
    with pytest.raises(HTTPException) as caught:
        com.correlation("Nd", query="election", method="pearson", db=s)
    assert caught.value.status_code == 503


def test_card_click_diagnostics_counts_every_match(monkeypatch):
    import src.briefing.card_diagnostics as cd
    import src.briefing.service as service

    monkeypatch.setattr(service, "_read_cache", lambda: {"generated_at": "2026-01-01T00:00:00+00:00", "cards": [
        {"type": "topic", "title": "election", "bucket": "investigate", "id": "c1", "n": _N, "key": "election"}]})
    monkeypatch.setattr(fts_mod, "search_ids", _capped(fts_mod.search_ids))
    log = cd.card_click_diagnostics(session=_session())
    rec = log["cards"][0]
    assert rec["click"]["mode"] == "search", rec
    assert rec["click"]["loads_n"] == _N, rec


@pytest.mark.parametrize("query", ["election", "source:wire", "election NOT nothing", '"policy debate"', "elect*", "author:nobody"])
def test_matches_sql_selects_the_set_search_total_counts(query):
    """The one-column SELECT the correlation and framing read is the uncapped search set, field-only queries included."""
    from sqlalchemy import text

    s = _session()
    s.get(Article, 2).quarantined = True  # the gate applies (and to article _N + 1, quarantined in _session)
    s.commit()
    sql, params = fts_mod.matches_sql(query, exclude_quarantined=True)
    got = sorted(r[0] for r in s.execute(text(sql), params))
    assert len(got) == fts_mod.search_total(s, query, exclude_quarantined=True)
    assert got == sorted(fts_mod.search_ids(s, query, -1, ranked=False, exclude_quarantined=True))
    assert 2 not in got and _N + 1 not in got


def test_a_purely_negative_query_counts_nothing():
    pytest.importorskip("scipy", reason="the commodity router needs the [analysis] extra")
    import src.api.commodity as com

    assert fts_mod.matches_sql("NOT election", exclude_quarantined=True) is None
    s = _session()
    s.add(CommodityPrice(symbol="Nd", observed_on=date(2026, 6, 1), price=1.0, currency="USD", unit="kg"))
    s.commit()
    out = com.correlation("Nd", query="NOT election", method="pearson", db=s)
    assert out["not_counted_yet"] == 0 and out["undated"]["n"] == 0, out


def test_framing_total_at_the_cap_with_nothing_queued(monkeypatch):
    """The plain COUNT branch of count_not_screened (no article queued for screening anywhere)."""
    pytest.importorskip("vaderSentiment")
    import src.api.framing as fr

    monkeypatch.setattr(fr, "search_ids", _capped(fts_mod.search_ids))
    monkeypatch.setattr(fr, "MAX_CANDIDATES", _CAP)
    out = fr.framing(query="election", limit=200, db=_session())
    assert out["total_n"] == _N and out["not_counted_yet"] == 0 and out["capped"] is True, out
