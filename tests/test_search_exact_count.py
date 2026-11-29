"""R864 (2), row 509: the exact total of a capped search, made in a second request.

``/api/articles`` says "At least N" past the candidate cap (row 508); ``/api/articles/count`` then counts every
match, unranked and uncapped, through the same quarantine gate and filters as the list. A count that cannot be made
says so with a reason and the screen keeps the lower bound. The cap is patched down to 5 by the shared fixture, with
12 broad matches, 5 exact ones and one quarantined broad match.
"""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path

from tests.test_search_total_cap import CAP, client  # noqa: F401  # the shared corpus fixture

ROOT = Path(__file__).resolve().parent.parent


def _get(c, path, **params):
    r = c.get(path, params=params)
    assert r.status_code == 200, r.text
    return r.json()


def test_the_count_makes_the_lower_bound_exact_and_leaves_quarantined_out(client):  # noqa: F811
    listed = _get(client, "/api/articles", query="broad")
    assert listed["total_exact"] is False and listed["total"] <= CAP
    d = _get(client, "/api/articles/count", query="broad")
    assert d == {"total": 12, "total_exact": True}  # 12 broad articles; the quarantined 13th is not counted


def test_the_count_agrees_with_the_list_below_the_cap(client):  # noqa: F811
    for q in ("exact", "exact 3", "broad story"):
        listed = _get(client, "/api/articles", query=q, limit=1000)
        counted = _get(client, "/api/articles/count", query=q)
        if listed["total_exact"]:
            assert counted["total"] == listed["total"], q


def test_the_count_takes_the_same_filters(client):  # noqa: F811
    # broad i is published 2026-01-01 + i days: from 2026-01-08 on, i = 7..11
    assert _get(client, "/api/articles/count", query="broad", start_date="2026-01-08")["total"] == 5
    with_q = _get(client, "/api/articles/count", query="broad", include_quarantined="true")
    assert with_q["total"] == 13


def test_a_count_past_its_deadline_says_it_was_not_made(client, monkeypatch):  # noqa: F811
    import src.database.maintenance as m

    @contextmanager
    def expired(session, seconds=None):
        raise m.StatementTimeout("deadline")
        yield  # pragma: no cover

    monkeypatch.setattr(m, "statement_deadline", expired)
    d = _get(client, "/api/articles/count", query="broad")
    assert d["total_exact"] is False and d["total"] is None and d["reason"] == "timeout"


def test_over_segments_the_count_is_not_made_here(client, monkeypatch):  # noqa: F811
    import src.database.segment_search as ss

    monkeypatch.setattr(ss, "active", lambda: object())
    d = _get(client, "/api/articles/count", query="broad")
    assert d == {"total": None, "total_exact": False, "reason": "segments"}


def test_unranked_search_ids_are_the_ranked_set(client):  # noqa: F811
    from src.api.main import app
    from src.database.fts import search_ids
    from src.database.session import get_db

    gen = app.dependency_overrides[get_db]()
    s = next(gen)
    try:
        ranked = search_ids(s, "broad", -1)
        assert ranked is not None and len(ranked) == 13
        assert sorted(search_ids(s, "broad", -1, ranked=False)) == sorted(ranked)
    finally:
        gen.close()


def test_the_screen_fills_the_count_aborts_it_and_drops_the_cap_hover():
    js = (ROOT / "src" / "static" / "app-analysis.js").read_text(encoding="utf-8")
    fill = js[js.index("async function _fillExactTotal"):][:3200]
    assert "/api/articles/count?" in fill and "signal: ctl.signal" in fill
    assert 'removeAttribute("title")' in fill  # the "full count was not made" hover goes once it is made
    assert "the full count could not be made" in fill
    assert '"it ran out of time"' in fill and '"the machine was short of memory"' in fill  # the reason, in the hover
    ds = js[js.index("async function doSearch"):][:600]
    assert "_countCtl.abort()" in ds  # a new search aborts the count of the old one
    assert "counting all…" in js and "_fillExactTotal(p, data.results.length, seq)" in js


def test_the_two_strings_are_in_every_locale():
    import json

    for f in sorted((ROOT / "src" / "static" / "locales").glob("*.json")):
        d = json.loads(f.read_text(encoding="utf-8"))
        for key in ("counting all…", "the full count could not be made"):
            assert d.get(key), (f.name, key)


def test_a_slow_count_never_holds_the_next_list(client, monkeypatch):  # noqa: F811
    """The count is a read in its own request and connection: while one is stuck, a list (the next search) answers."""
    import threading
    import time

    import src.api.main as main_mod

    real = main_mod.search_ids
    entered, release = threading.Event(), threading.Event()

    def slow(*a, **k):
        if k.get("ranked") is False:
            entered.set()
            release.wait(10)
        return real(*a, **k)

    monkeypatch.setattr(main_mod, "search_ids", slow)
    got: dict = {}
    th = threading.Thread(target=lambda: got.update(r=client.get("/api/articles/count", params={"query": "broad"})))
    th.start()
    try:
        assert entered.wait(10)
        t0 = time.perf_counter()
        listed = client.get("/api/articles", params={"query": "exact"})
        took = time.perf_counter() - t0
        assert listed.status_code == 200 and listed.json()["total"] == CAP
        assert took < 5 and th.is_alive()  # answered while the count was still held
    finally:
        release.set()
        th.join(15)
    assert got["r"].json() == {"total": 12, "total_exact": True}
