"""Row 1092: the counts behind one relevance order over every part, read without keeping every matching row.

``file_counts`` (nHit counted inside the index; the candidates' instance counts read by the cheaper of a scored pass
that keeps only them, or a small in-memory index of their values) must give exactly what ``file_counts_scan`` (one
scored scan of every phrase's rows, kept) gives, for every query form, by either read, and across searches that reuse
what an earlier one learnt."""

from __future__ import annotations

import random
import sqlite3

import pytest

from src.database import fts, fts_norm
from src.database import global_rank as gr
from tests.test_search_relevance_one_order_row1089 import _QUERIES, _build

#: 0 forces the in-memory index, a huge value the scored pass.
_READS = {"in-memory index": 0, "scored pass": 10**12}


def _plain(fc: gr.FileCounts) -> dict:
    return {k: {r: tuple(v) for r, v in d.items()} for k, d in fc.counts.items()}


@pytest.mark.parametrize("cost", list(_READS.values()), ids=list(_READS))
def test_both_reads_give_what_the_full_scan_gives(tmp_path, monkeypatch, cost):
    monkeypatch.setattr(gr, "_SCRATCH_COST", cost)
    _s, whole = _build(tmp_path, monkeypatch, 1092, key=None)
    con = sqlite3.connect(whole / "open_omniscience.db")
    fts_norm.register(con)
    rng = random.Random(5)
    raw = ['"grain wheat"', '^"harbour"', 'title:"port rail"', '"price ind"*', 'gra*']
    n = 0
    for q in list(_QUERIES) + raw:
        match = q if q.startswith(("^", '"price', '"grain', "title:")) else fts.build_match(q, grammar=True)
        try:
            _tree, phrases = gr.phrases_of(match)
        except gr.NotCovered:
            continue
        ids = [int(r[0]) for r in con.execute("SELECT rowid FROM article_fts WHERE article_fts MATCH ?", (match,))]
        rng.shuffle(ids)
        ids = ids[:150]
        a = gr.file_counts_scan(con, ("scan", q, cost), phrases, ids)
        b = gr.file_counts(con, ("lean", q, cost), phrases, ids)
        assert a is not None and b is not None
        assert a.hits == b.hits, q
        assert a.lengths == b.lengths, q
        assert _plain(a) == _plain(b), q
        n += 1
    assert n > 10


@pytest.mark.parametrize("cost", list(_READS.values()), ids=list(_READS))
def test_counts_kept_from_earlier_searches_stay_exact(tmp_path, monkeypatch, cost):
    monkeypatch.setattr(gr, "_SCRATCH_COST", cost)
    _s, whole = _build(tmp_path, monkeypatch, 77, key=None)
    con = sqlite3.connect(whole / "open_omniscience.db")
    fts_norm.register(con)
    rng = random.Random(9)
    all_ids = [int(r[0]) for r in con.execute("SELECT rowid FROM article_fts")]
    qs = ["harbour", "harbour rail", "rail", "title:harbour", "harbour OR grain", '"grain wheat"', "rail"]
    for k in range(25):
        q = rng.choice(qs)
        _tree, phrases = gr.phrases_of(fts.build_match(q, grammar=True))
        ids = rng.sample(all_ids, 60)
        a = gr.file_counts_scan(con, ("scan", cost), phrases, ids)
        b = gr.file_counts(con, ("lean", cost), phrases, ids)
        assert a is not None and b is not None
        assert a.hits == b.hits and a.lengths == b.lengths, q
        assert a.counts == b.counts, (k, q)


def test_the_kept_rows_stay_bounded(tmp_path, monkeypatch):
    monkeypatch.setattr(gr, "_CAND_MAX", 50)
    _s, whole = _build(tmp_path, monkeypatch, 77, key=None)
    con = sqlite3.connect(whole / "open_omniscience.db")
    fts_norm.register(con)
    all_ids = [int(r[0]) for r in con.execute("SELECT rowid FROM article_fts")]
    _tree, phrases = gr.phrases_of(fts.build_match("harbour", grammar=True))
    for k in range(6):
        gr.file_counts(con, ("bound", k), phrases, all_ids[:40])
    assert gr._cand_held <= 50 + 40


def test_a_quoted_phrase_holding_a_colon_is_not_read_as_a_column_filter():
    """The Opus read of #2699: ``"ratio 3 : 1"`` is a phrase, not the column ``"ratio 3`` filtering ``1"``."""
    assert gr._phrase_parts('"ratio 3 : 1"') == (None, False, "ratio 3 : 1", False)
    assert gr._phrase_parts('^ "a : b"*') == (None, True, "a : b", True)
    assert gr._phrase_parts('title : "a : b"') == ("title", False, "a : b", False)
    assert gr._phrase_parts('title : ^ "harbour"') == ("title", True, "harbour", False)


def test_the_bound_counts_every_phrase_searched_not_only_rows(tmp_path, monkeypatch):
    """Many different phrases over the same rows of one file state still stay within the bound."""
    monkeypatch.setattr(gr, "_CAND_MAX", 300)
    gr._CAND.clear()
    monkeypatch.setattr(gr, "_cand_held", 0)
    _s, whole = _build(tmp_path, monkeypatch, 77, key=None)
    con = sqlite3.connect(whole / "open_omniscience.db")
    fts_norm.register(con)
    ids = [int(r[0]) for r in con.execute("SELECT rowid FROM article_fts LIMIT 40")]
    for w in ["harbour", "rail", "storm", "grain", "wheat", "price", "index", "port", "crane", "w3", "w7", "w12"]:
        _tree, phrases = gr.phrases_of(fts.build_match(w, grammar=True))
        gr.file_counts(con, ("one state", 1), phrases, ids)
        assert gr._cand_held == sum(k.size() for k in gr._CAND.values())
        assert gr._cand_held <= 300
