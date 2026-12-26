"""Row 1484: Home's trends and the theme figures, answered from the keyword rollup, hold only the keywords they read.

Every keyword of both windows used to come back as a list, a dict and a second dict: about 300 bytes each, a gigabyte at 700,000 articles, each time the
trends were computed. Here a store with far more keywords than the trends read: the answers are the same as before, and few keywords reach Python."""

from __future__ import annotations

import random
from datetime import date, timedelta

import pytest

from src.analytics import columnar, rollup_serve

pytestmark = pytest.mark.skipif(not columnar.duckdb_available(), reason="duckdb not installed (optional [columnar] extra)")

END = date(2026, 12, 24)
LO, BASE_HI = END - timedelta(days=6), END - timedelta(days=7)
BASE_LO = BASE_HI - timedelta(days=29)


@pytest.fixture()
def con():
    import duckdb

    c = duckdb.connect()
    c.execute("CREATE TABLE keyword_daily (keyword_id BIGINT, day DATE, mentions BIGINT, articles_on_day BIGINT)")
    rng = random.Random(1484)
    # one row per keyword and day, as the build writes it; most keywords are rare
    rows = {(kid, END - timedelta(days=rng.randrange(60))): (1 if rng.random() < 0.97 else rng.randrange(2, 9)) for kid in range(1, 4001) for _ in range(3)}
    c.execute("INSERT INTO keyword_daily SELECT UNNEST(?), UNNEST(?), UNNEST(?), 1", [[k for k, _d in rows], [d for _k, d in rows], list(rows.values())])
    yield c
    c.close()


def _whole(con, lo, hi) -> dict[int, int]:
    return {k: v[0] for k, v in columnar.windowed_term_counts(con, start_day=lo, end_day=hi).items()}


@pytest.mark.parametrize("floor", [1, 2, 3, 6, 10_000])
def test_the_trend_counts_are_the_whole_windows_kept_to_the_floor(con, floor):
    recent, prior, keywords = columnar.windowed_growth_counts(con, lo=LO, hi=END, base_lo=BASE_LO, base_hi=BASE_HI, min_recent=floor)
    whole, before = _whole(con, LO, END), _whole(con, BASE_LO, BASE_HI)
    assert keywords == len(whole) > 500
    assert recent == {k: n for k, n in whole.items() if n >= floor}
    assert prior == {k: before[k] for k in recent if k in before}
    assert list(recent) == sorted(recent), "by keyword, so two terms with the same score rank alike however they are read"


def test_an_empty_rollup_has_no_trends(con):
    con.execute("DELETE FROM keyword_daily")
    assert columnar.windowed_growth_counts(con, lo=LO, hi=END, base_lo=BASE_LO, base_hi=BASE_HI, min_recent=1) == ({}, {}, 0)
    assert columnar.windowed_total(con, start_day=LO, end_day=END) == 0


def test_named_keywords_and_the_total_are_the_whole_window_s(con):
    whole = _whole(con, LO, END)
    some = set(list(whole)[:5]) | {999_999}
    assert columnar.windowed_term_counts(con, start_day=LO, end_day=END, only=some) == {
        k: v for k, v in columnar.windowed_term_counts(con, start_day=LO, end_day=END).items() if k in some}
    assert columnar.windowed_term_counts(con, start_day=LO, end_day=END, only=()) == {}
    assert columnar.windowed_total(con, start_day=LO, end_day=END) == sum(whole.values())


class _Failing:
    def __init__(self, name: str) -> None:
        self.error = type(name, (Exception,), {})

    def execute(self, *_a):
        raise self.error("engine")


def test_an_engine_error_answers_as_the_whole_window_does():
    """R194: the engine's own memory wall is read live, another error answers empty; both are counted."""
    for name, growth, total in (("OutOfMemoryException", None, None), ("RuntimeError", ({}, {}, 0), 0)):
        before = {(r["query"], r["error"]): r["count"] for r in _fallbacks()}
        failing = _Failing(name)
        assert columnar.windowed_growth_counts(failing, lo=LO, hi=END, base_lo=BASE_LO, base_hi=BASE_HI, min_recent=1) == growth
        assert columnar.windowed_total(failing, start_day=LO, end_day=END) == total
        after = {(r["query"], r["error"]): r["count"] for r in _fallbacks()}
        for query in ("growth-counts", "window-total"):
            assert after[query, name] == before.get((query, name), 0) + 1


def _fallbacks() -> list[dict]:
    return columnar.serve_fallback_counts()["fallbacks"]


def test_no_reader_of_the_rollup_asks_for_every_keyword(monkeypatch):
    """The three readers: the trends, a theme's own figures and the corpus total its share is of."""
    from src.analytics import queries, supergroup_rising, supergroup_stats

    asked: list[tuple] = []
    monkeypatch.setattr(rollup_serve, "windowed_counts", lambda _db, *, lo, hi, only=None: asked.append(("counts", only)) or {})
    monkeypatch.setattr(rollup_serve, "windowed_total", lambda _db, *, lo, hi: asked.append(("total", None)) or 7)
    monkeypatch.setattr(rollup_serve, "growth_counts", lambda _db, **kw: asked.append(("growth", kw["min_recent"])) or ({}, {}, 12))
    assert supergroup_rising._corpus_volume(None, LO, END) == 7
    assert supergroup_stats._windowed_sum(None, {3, 4}, LO, END) == 0
    monkeypatch.setattr(queries, "_hidden_predicate", lambda: lambda _t: False)
    monkeypatch.setattr(queries, "annotate_label_languages", lambda *_a, **_k: None)
    monkeypatch.setattr(queries, "_tentative_for", lambda *_a, **_k: {})
    out = queries.trending(None, window_days=7, baseline_days=30, min_recent=3)
    assert out["keywords_with_recent_mentions"] == 12 and out["terms"] == []
    assert asked == [("total", None), ("counts", {3, 4}), ("growth", 3)]
