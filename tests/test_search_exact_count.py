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


def test_a_segment_that_cannot_be_counted_makes_no_count(client, monkeypatch):  # noqa: F811
    """Stage 4f counts every segment file (tests/test_segment_search.py); one it cannot read makes no count at all."""
    import src.database.segment_search as ss

    monkeypatch.setattr(ss, "active", lambda: object())
    monkeypatch.setattr(
        ss, "search_everywhere",
        lambda *a, **k: ss.Hits(ids=[], where={}, coverage=ss.Coverage(searched=0, total=1, not_searched=[1])),
    )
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
    from tests.js_source_helper import function_body, read_static

    js = read_static("app-analysis.js")
    fill = function_body(js, "_fillExactTotal")
    assert "/api/articles/count?" in fill and "signal: ctl.signal" in fill
    assert 'removeAttribute("title")' in fill  # the "full count was not made" hover goes once it is made
    assert "the full count could not be made" in fill
    assert '"it ran out of time"' in fill and '"the machine was short of memory"' in fill  # the reason, in the hover
    ds = function_body(js, "doSearch")
    assert "_countCtl.abort()" in ds  # a new search aborts the count of the old one
    assert "counting all…" in js and "_fillExactTotal(p, data.results.length, seq)" in js


def test_the_two_strings_are_in_every_locale():
    import json

    for f in sorted((ROOT / "src" / "static" / "locales").glob("*.json")):
        d = json.loads(f.read_text(encoding="utf-8"))
        for key in ("counting all…", "the full count could not be made"):
            assert d.get(key), (f.name, key)


#: How long the held count waits to be let go before it goes on by itself. No bound on the list: this only ends a run in
#: which the list never answers while the count is held, and that run fails on the asserts below.
_COUNT_HELD_S = 120.0


def test_a_slow_count_never_holds_the_next_list(client, monkeypatch):  # noqa: F811
    """The count is a read in its own request and connection: while one is stuck, a list (the next search) answers.

    Row 772: proved by ORDER, with no wall-clock bound on the list (the old one, 5 s, was missed once on a loaded macOS
    runner at 6.04 s and met on the re-run). The count is held inside its read until this test lets it go, and this test
    lets it go only after the list has answered; so a list that answered did so while the count was held, however long it
    took. The count's stand-in says how its wait ended: let go by the test, or run out, which is a list that waited for it."""
    import threading

    import src.api.main as main_mod

    real = main_mod.search_ids
    entered, release, count_went_on = threading.Event(), threading.Event(), threading.Event()
    held: dict = {}

    def slow(*a, **k):
        if k.get("ranked") is False:
            entered.set()
            held["let_go"] = release.wait(_COUNT_HELD_S)
            count_went_on.set()
        return real(*a, **k)

    monkeypatch.setattr(main_mod, "search_ids", slow)
    got: dict = {}
    th = threading.Thread(target=lambda: got.update(r=client.get("/api/articles/count", params={"query": "broad"})))
    th.start()
    try:
        assert entered.wait(10)
        listed = client.get("/api/articles", params={"query": "exact"})
        # read before anything lets the count go: the list answered, and the count is still inside its held read
        still_held = not count_went_on.is_set() and th.is_alive()
        assert listed.status_code == 200 and listed.json()["total"] == CAP
        assert still_held, "the list answered only once the count had gone on: it waited for the count"
    finally:
        release.set()
        th.join(15)
    assert held["let_go"] is True, "the count was let go by this test, after the list answered; its wait never ran out"
    assert got["r"].json() == {"total": 12, "total_exact": True}


def test_five_rapid_counts_leave_at_most_one_running(client, monkeypatch):  # noqa: F811
    """R864 (2), Plan's condition on #2489: a newer count supersedes every older one (an interrupt on its connection),
    so five counts sent in a row leave at most one reading the store, and only the last answers with a figure."""
    import threading

    from sqlalchemy import text

    import src.api.main as main_mod

    monkeypatch.setenv("OO_SEARCH_COUNT_DEADLINE_S", "60")  # only a supersede can stop the slow ones
    real = main_mod.search_ids
    calls = {"n": 0}
    lock = threading.Lock()
    entered = [threading.Event() for _ in range(5)]

    def slow_first_four(*a, **k):
        if k.get("ranked") is False:
            with lock:
                i = calls["n"]
                calls["n"] += 1
            entered[i].set()
            if i < 4:  # a read that never ends on its own: only an interrupt stops it
                a[0].execute(text(
                    "WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM c) SELECT count(*) FROM c"
                )).all()
        return real(*a, **k)

    monkeypatch.setattr(main_mod, "search_ids", slow_first_four)

    def running() -> int:
        with main_mod._COUNTS_LOCK:
            return len(set(main_mod._COUNTS_IN_FLIGHT) - main_mod._COUNTS_SUPERSEDED)

    got: list[dict] = [{} for _ in range(4)]
    threads = []
    for i in range(4):
        th = threading.Thread(
            target=lambda i=i: got[i].update(r=client.get("/api/articles/count", params={"query": "broad"}))
        )
        th.start()
        threads.append(th)
        assert entered[i].wait(10), i
        assert running() <= main_mod._MAX_COUNTS_IN_FLIGHT, i
    last = client.get("/api/articles/count", params={"query": "broad"})
    for th in threads:
        th.join(10)
        assert not th.is_alive()  # each slow one was stopped, not left to its 60 s deadline
    assert last.json() == {"total": 12, "total_exact": True}
    for g in got:
        assert g["r"].status_code == 200
        assert g["r"].json() == {"total": None, "total_exact": False, "reason": "superseded"}
    assert not main_mod._COUNTS_IN_FLIGHT and not main_mod._COUNTS_SUPERSEDED


def test_only_an_interrupt_is_read_as_superseded():
    """A superseded count that fails for another reason (a bad query, I/O, a damaged file) raises as usual."""
    import sqlite3

    from sqlalchemy.exc import OperationalError

    from src.api.main import _is_interrupt

    def raw(msg, code):
        e = sqlite3.OperationalError(msg)
        e.sqlite_errorcode = code  # what the driver attaches (sqlite3 and sqlcipher3 alike)
        return e

    def wrapped(msg, code):
        try:
            try:
                raise raw(msg, code)
            except sqlite3.OperationalError as inner:
                raise OperationalError("SELECT 1", {}, inner) from inner
        except OperationalError as outer:
            return outer

    assert _is_interrupt(wrapped("interrupted", 9))
    assert _is_interrupt(raw("interrupted", 9))
    assert not _is_interrupt(wrapped("disk I/O error", 10))
    assert not _is_interrupt(wrapped("database disk image is malformed", 11))
    assert not _is_interrupt(wrapped("interrupted", 1))  # the words alone are not the interrupt
    assert not _is_interrupt(RuntimeError("interrupted"))


def test_a_real_error_in_a_superseded_count_is_not_hidden(client, monkeypatch):  # noqa: F811
    import src.api.main as main_mod

    real = main_mod.search_ids

    def broken(*a, **k):
        if k.get("ranked") is False:
            with main_mod._COUNTS_LOCK:  # superseded, as by a newer count, but failing for its own reason
                main_mod._COUNTS_SUPERSEDED.update(main_mod._COUNTS_IN_FLIGHT)
            raise ValueError("not an interrupt")
        return real(*a, **k)

    monkeypatch.setattr(main_mod, "search_ids", broken)
    from fastapi.testclient import TestClient

    with TestClient(main_mod.app, raise_server_exceptions=False) as c2:
        r = c2.get("/api/articles/count", params={"query": "broad"})
    assert r.status_code == 500
    assert not main_mod._COUNTS_IN_FLIGHT and not main_mod._COUNTS_SUPERSEDED


def test_segments_appearing_mid_count_say_segments(client, monkeypatch):  # noqa: F811
    import src.api.main as main_mod

    def segs_now(*a, **k):
        raise main_mod.CountOverSegments("segments appeared")

    monkeypatch.setattr(main_mod, "_query_articles", segs_now)
    assert _get(client, "/api/articles/count", query="broad") == {"total": None, "total_exact": False, "reason": "segments"}


def test_a_watcher_that_cannot_start_leaves_no_count_registered(client, monkeypatch):  # noqa: F811
    import threading

    import src.api.main as main_mod

    real_thread = threading.Thread
    tried: list[str] = []

    class NoStart(real_thread):
        def start(self):
            if self.name == "oo-count-supersede":  # only the count's watcher fails to start
                tried.append(self.name)
                raise RuntimeError("can't start new thread")
            super().start()

    monkeypatch.setattr(main_mod.threading, "Thread", NoStart)
    from fastapi.testclient import TestClient

    with TestClient(main_mod.app, raise_server_exceptions=False) as c2:
        assert c2.get("/api/articles/count", params={"query": "broad"}).status_code == 500
    assert tried == ["oo-count-supersede"]
    assert not main_mod._COUNTS_IN_FLIGHT and not main_mod._COUNTS_SUPERSEDED
