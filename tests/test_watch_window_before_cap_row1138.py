"""Row 1138 (R1081): a watch's recency window is applied inside the search, before any cap.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

The watch matcher asked full-text search for the best ``MAX_CANDIDATES`` (20,000) matches by relevance and applied the
window to those, so a broad watch whose recent matches ranked lower counted only the recent ones among the best 20,000:
it under-counted, or never fired. The cap is patched down to a handful here, so a small corpus crosses it.

Pinned: a broad watch whose recent matches all rank below the cap fires with the exact count (fails before the fix);
the exact date rule still decides (published date first, then ingest date, an undated article counts as recent); the
quarantine gate holds; a field-only watch is windowed the same way; the window is read from the date indexes alone and
the search stays a plain MATCH; dates within a day of the cutoff are judged by the exact rule; an article committed after
the window was read goes to its row; a deadline stop ends the pass with the watch unstamped; a firing's id list is
bounded while its count is not, and the card says so (only for that cap); a store without a date index gives the same
answer; watches of different window lengths in one pass each get their own window; a window the indexes cannot give
falls back to the row read rather than a miss, while a real statement deadline inside it still ends the pass; a date
text the indexes cannot read goes to the row.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import event
from sqlalchemy.orm import sessionmaker

from src.analytics import watches as W
from src.database import fts
from src.database.models import Article, Base, Source
from tests._app_engine import app_sqlite_engine
from tests.node_program import node_file

CAP = 5


@pytest.fixture()
def db(tmp_path, monkeypatch):
    from src.database.fts_norm import install_pool_hook

    install_pool_hook()
    engine = app_sqlite_engine(tmp_path / "s.db", future=True, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    fts.ensure_fts(engine)
    # search_ids' default limit is MAX_CANDIDATES; lowered so a small corpus crosses it
    import inspect

    defaults = list(fts.search_ids.__defaults__)
    defaults[0] = CAP
    monkeypatch.setattr(fts.search_ids, "__defaults__", tuple(defaults))
    assert inspect.signature(fts.search_ids).parameters["limit"].default == CAP
    s = sessionmaker(bind=engine, future=True)()
    s.add(Source(id=1, name="S", domain="x.test", ))
    s.commit()
    try:
        yield s
    finally:
        s.close()
        engine.dispose()


_n = [0]


def _art(db, *, strong: bool, days_ago: float | None, created_days_ago: float | None = None, author: str | None = None):
    _n[0] += 1
    h = f"h{_n[0]}"
    when = None if days_ago is None else (datetime.now(UTC) - timedelta(days=days_ago)).replace(tzinfo=None)
    created = when if created_days_ago is None else (datetime.now(UTC) - timedelta(days=created_days_ago)).replace(tzinfo=None)
    title = "flood flood flood" if strong else "report"
    body = ("flood " * 20) if strong else ("a long report of the day " * 40 + "flood")
    a = Article(url=f"https://x.test/{h}", canonical_url=f"https://x.test/{h}", source_id=1, title=title,
                content=body, hash=h, language="en", published_at=when, created_at=created, author=author)
    db.add(a)
    db.commit()
    return a.id


def _fire(db, query, *, threshold, window_days=7):
    W.create_watch(db, name="W", query=query, threshold=threshold, window_days=window_days)
    db.commit()
    fired = W.evaluate_watches(db)
    db.commit()
    return fired


def test_recent_matches_ranked_below_the_cap_still_fire_with_the_exact_count(db):
    for _ in range(CAP + 3):
        _art(db, strong=True, days_ago=60)  # old, and the best matches by relevance
    recent = {_art(db, strong=False, days_ago=1) for _ in range(4)}
    assert not recent & set(fts.search_ids(db, "flood", exclude_quarantined=True))  # all below the cap
    fired = _fire(db, "flood", threshold=3)
    assert len(fired) == 1, fired
    assert fired[0]["n_articles"] == 4 and set(fired[0]["article_ids"]) == recent


def test_the_exact_date_rule_still_decides(db):
    for _ in range(CAP + 1):
        _art(db, strong=True, days_ago=60)
    keep = {
        _art(db, strong=False, days_ago=2),  # published in the window
        _art(db, strong=False, days_ago=None, created_days_ago=1),  # no published date: ingested in the window
    }
    _art(db, strong=False, days_ago=40, created_days_ago=1)  # published long ago, ingested recently: not recent
    fired = _fire(db, "flood", threshold=1)
    assert len(fired) == 1 and set(fired[0]["article_ids"]) == keep, fired


def test_a_field_only_watch_is_windowed_too(db):
    for _ in range(CAP + 2):
        _art(db, strong=True, days_ago=0.5, author="ana")  # the newest: a field-only query lists newest first
    old = {_art(db, strong=False, days_ago=90, author="ana") for _ in range(2)}
    fired = _fire(db, "author:ana", threshold=1, window_days=7)
    assert len(fired) == 1 and fired[0]["n_articles"] == CAP + 2 and not old & set(fired[0]["article_ids"])


def test_the_window_is_read_from_the_date_indexes_and_the_search_is_a_plain_match(db):
    for _ in range(3):
        _art(db, strong=False, days_ago=1)
    seen: list[tuple[str, object]] = []

    def grab(_conn, _cursor, statement, parameters, _context, _many):
        if "INDEXED BY idx_article_" in statement or "MATCH" in statement:
            seen.append((statement, parameters))

    engine = db.get_bind()
    event.listen(engine, "before_cursor_execute", grab)
    try:
        assert len(_fire(db, "flood", threshold=1)) == 1
    finally:
        event.remove(engine, "before_cursor_execute", grab)
    window = [x for x in seen if "INDEXED BY" in x[0]]
    search = [x for x in seen if "MATCH" in x[0]]
    # the pass's undated set (published date NULL, then empty) and the window's two published-date ranges; no article
    # is undated, so the ingest-date ranges are not read at all
    assert len(window) == 4 and search, seen
    raw = engine.raw_connection()
    try:
        for statement, params in window + search:
            plan = [r[3] for r in raw.cursor().execute("EXPLAIN QUERY PLAN " + statement, params).fetchall()]
            assert not any(p.startswith("SCAN articles") for p in plan), " | ".join(plan)
            if statement in {w[0] for w in window}:
                reads = [p for p in plan if p.startswith(("SEARCH", "SCAN"))]
                assert reads and all("COVERING INDEX" in p for p in reads), " | ".join(plan)
            # the search is driven by the MATCH, never by an id list pushed into FTS5 (``0:=M``)
            assert not any(":=M" in p for p in plan), " | ".join(plan)
    finally:
        raw.close()


def test_an_undated_article_counts_and_quarantined_or_leaving_ones_never_do(db):
    from sqlalchemy import text

    keep = _art(db, strong=False, days_ago=None)
    db.execute(text("UPDATE articles SET published_at = NULL, created_at = NULL WHERE id = :i"), {"i": keep})
    hidden = _art(db, strong=False, days_ago=1)
    db.execute(text("UPDATE articles SET quarantined = 1 WHERE id = :i"), {"i": hidden})
    db.add(Source(id=2, name="Leaving", domain="y.test"))
    db.commit()
    leaving = _art(db, strong=False, days_ago=1)
    db.execute(text("UPDATE articles SET source_id = 2 WHERE id = :i"), {"i": leaving})
    db.execute(text("INSERT INTO derived_meta(key, value) VALUES ('segment_delete.source.2', '1')"))
    db.commit()
    fired = _fire(db, "flood", threshold=1)
    assert len(fired) == 1 and fired[0]["article_ids"] == [keep], fired


def test_a_firing_counts_every_match_but_keeps_a_bounded_id_list(db, monkeypatch):
    monkeypatch.setattr(W, "_MAX_FIRING_IDS", 3)
    recent = sorted(_art(db, strong=False, days_ago=1) for _ in range(7))
    fired = _fire(db, "flood", threshold=1)
    newest = recent[::-1][:3]  # newest first, so a surface that opens fewer still opens the latest
    assert fired[0]["n_articles"] == 7 and fired[0]["article_ids"] == newest, fired
    assert fired[0]["ids_capped"] is True  # the evaluate route's rows carry the flag too
    latest = W.recent_fired_watches(db)[0]
    assert latest["n_articles"] == 7 and latest["article_ids"] == newest


def test_a_store_without_a_date_index_gives_the_same_answer(db):
    from sqlalchemy import text

    db.execute(text("DROP INDEX idx_article_published_at"))
    db.commit()
    for _ in range(CAP + 3):
        _art(db, strong=True, days_ago=60)
    recent = {_art(db, strong=False, days_ago=1) for _ in range(3)}
    fired = _fire(db, "flood", threshold=3)
    assert len(fired) == 1 and set(fired[0]["article_ids"]) == recent, fired


def test_dates_within_a_day_of_the_cutoff_are_judged_by_the_exact_rule(db):
    """The indexes settle a date a day or more from the cutoff; nearer ones read the row (the old exact rule)."""
    from sqlalchemy import text

    hour = 1 / 24
    pub_in = _art(db, strong=False, days_ago=7 - hour)
    pub_out = _art(db, strong=False, days_ago=7 + hour)
    made_in = _art(db, strong=False, days_ago=None, created_days_ago=7 - hour)
    made_out = _art(db, strong=False, days_ago=None, created_days_ago=7 + hour)
    db.execute(text("UPDATE articles SET published_at = NULL WHERE id IN (:a, :b)"), {"a": made_in, "b": made_out})
    db.commit()
    fired = _fire(db, "flood", threshold=1, window_days=7)
    assert len(fired) == 1 and set(fired[0]["article_ids"]) == {pub_in, made_in}, (fired, pub_out, made_out)


def test_an_article_committed_after_the_window_was_read_is_asked_of_its_row(db):
    from datetime import datetime as _dt

    old = _art(db, strong=False, days_ago=30)
    cutoff = (_dt.now(UTC) - timedelta(days=7)).replace(tzinfo=None)
    window = W._DateWindow(db, cutoff, W._Undated(db))
    late = _art(db, strong=False, days_ago=0)  # in none of the window's ranges
    assert window.sort(old) == "out" and window.sort(late) == "edge"


def test_a_deadline_stop_inside_the_streamed_search_ends_the_pass_and_leaves_the_watch_unstamped(db):
    import sqlite3

    _art(db, strong=False, days_ago=1)
    W.create_watch(db, name="W", query="flood", threshold=1, window_days=7)
    db.commit()

    def interrupted(session, query, *, keep=None):
        keep(1)  # the window is built, then the read is interrupted mid-stream
        raise sqlite3.OperationalError("interrupted")

    interrupted.takes_window = True
    with pytest.raises(sqlite3.OperationalError):
        W.evaluate_watches(db, matcher=interrupted)
    db.rollback()
    assert all(w["last_evaluated_at"] is None for w in W.list_watches(db))


def test_the_card_says_when_it_opens_fewer_articles_than_it_counts(db, monkeypatch):
    from src.briefing import card_audit, producers

    monkeypatch.setattr(W, "_MAX_FIRING_IDS", 2)
    for _ in range(4):
        _art(db, strong=False, days_ago=1)
    _fire(db, "flood", threshold=1)
    cards = producers.watch_matches(db)
    assert len(cards) == 1
    card = cards[0]
    labels = [row["label"] for row in card.trigger["math"]]
    assert card.n == 4 and len(card.article_ids) == 2 and card.signal.get("ids_capped") is True
    assert "Articles the card opens (the latest ingested)" in labels
    assert card.caveat.endswith("opens the latest 2 ingested."), card.caveat  # beside the open action
    caveat_frame = card.i18n["caveat"][1]
    assert caveat_frame["v"] == {"opened": 2}, caveat_frame  # a number, so each language writes it its own way
    assert W.watch_history(db, W.list_watches(db)[0]["id"])[0]["ids_capped"] is True
    from src.analytics import alerts

    entry = alerts.compute_alerts(db, snapshot={})["tiers"]["watch"]["watches"][0]
    assert entry["ids_capped"] is True and entry["n_opened"] == 2 and entry["n_articles"] == 4
    fidelity = card_audit._corpus_fidelity(card, {"total": 2, "resolved_total": 2})
    assert fidelity["n_matches_ids"] is None


def test_watches_of_different_window_lengths_in_one_pass_each_get_their_own_window(db):
    """The pass shares one window per window LENGTH: a 60-day watch must not reuse the 7-day one, nor the reverse."""
    for _ in range(CAP + 2):
        _art(db, strong=True, days_ago=200)
    week = {_art(db, strong=False, days_ago=1)}
    month = {_art(db, strong=False, days_ago=30) for _ in range(3)}
    for name, days in (("a", 7), ("b", 60), ("c", 7)):
        W.create_watch(db, name=name, query="flood", threshold=1, window_days=days)
    db.commit()
    reads: list[str] = []

    def grab(_conn, _cursor, statement, _parameters, _context, _many):
        if "INDEXED BY idx_article_" in statement:
            reads.append(statement)

    engine = db.get_bind()
    event.listen(engine, "before_cursor_execute", grab)
    try:
        fired = {f["name"]: f for f in W.evaluate_watches(db)}
    finally:
        event.remove(engine, "before_cursor_execute", grab)
    db.commit()
    assert set(fired["a"]["article_ids"]) == week and set(fired["c"]["article_ids"]) == week
    assert set(fired["b"]["article_ids"]) == week | month and fired["b"]["n_articles"] == 4
    assert len(reads) == 2 + 2 * 2, reads  # the undated set once, two ranges for each of the two lengths


def test_a_window_the_indexes_cannot_give_falls_back_to_the_rows(db, monkeypatch, caplog):
    import logging
    import sqlite3

    for _ in range(CAP + 3):
        _art(db, strong=True, days_ago=60)
    recent = {_art(db, strong=False, days_ago=1) for _ in range(4)}

    def broken(self, session, cutoff_naive, undated):
        raise sqlite3.DatabaseError("database disk image is malformed")

    monkeypatch.setattr(W._DateWindow, "__init__", broken)
    with caplog.at_level(logging.WARNING, logger=W.__name__):
        fired = _fire(db, "flood", threshold=3)
    assert len(fired) == 1 and fired[0]["n_articles"] == 4 and set(fired[0]["article_ids"]) == recent, fired
    assert any("read their rows instead" in r.getMessage() for r in caplog.records)


def test_a_real_statement_deadline_inside_the_window_build_still_ends_the_pass(db, monkeypatch):
    from src.database.maintenance import StatementTimeout, statement_deadline

    _art(db, strong=False, days_ago=1)
    W.create_watch(db, name="W", query="flood", threshold=1, window_days=7)
    db.commit()
    real = W._Undated.__init__

    def slow(self, session):
        real(self, session)
        from sqlalchemy import text

        # a long read on the watch's own session while the search's cursor is still open: the deadline interrupts it
        session.execute(text(
            "WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM c LIMIT 50000000) SELECT count(*) FROM c"
        )).scalar()

    monkeypatch.setattr(W._Undated, "__init__", slow)
    with pytest.raises(StatementTimeout), statement_deadline(db, 0.2):
        W.evaluate_watches(db, flush=False)
    db.rollback()
    assert all(w["last_evaluated_at"] is None for w in W.list_watches(db))


def test_a_date_text_the_indexes_cannot_read_goes_to_the_row(db):
    from sqlalchemy import text

    cutoff = (datetime.now(UTC) - timedelta(days=7)).replace(tzinfo=None)
    ids = [_art(db, strong=False, days_ago=30) for _ in range(5)]
    unpadded, word, blank, made_blank = ids[:4]  # an unpadded date sorting past the upper bound, a word, empty texts
    good_old = ids[4]
    db.execute(text("UPDATE articles SET published_at = '3000-1-5 10:00:00' WHERE id = :i"), {"i": unpadded})
    db.execute(text("UPDATE articles SET published_at = 'unknown' WHERE id = :i"), {"i": word})
    db.execute(text("UPDATE articles SET published_at = '' WHERE id = :i"), {"i": blank})
    db.execute(text("UPDATE articles SET published_at = NULL, created_at = '' WHERE id = :i"), {"i": made_blank})
    db.commit()
    window = W._DateWindow(db, cutoff, W._Undated(db))
    assert [window.sort(i) for i in (unpadded, word, blank, made_blank)] == ["edge"] * 4
    assert window.sort(good_old) == "out"


def test_only_the_firing_cap_excuses_a_card_that_opens_fewer_than_it_counts(db):
    from sqlalchemy import text

    from src.briefing import card_audit, producers

    ids = [_art(db, strong=False, days_ago=1) for _ in range(3)]
    _fire(db, "flood", threshold=1)
    db.execute(text("UPDATE watch_matches SET article_ids = :a"), {"a": f"[{ids[0]}]"})  # fewer, but not by the cap
    db.commit()
    card = producers.watch_matches(db)[0]
    assert card.n == 3 and len(card.article_ids) == 1 and "ids_capped" not in card.signal
    assert "opens the latest" not in card.caveat
    assert card_audit._corpus_fidelity(card, {"total": 1, "resolved_total": 1})["n_matches_ids"] is False


def test_a_watch_whose_window_no_date_can_hold_fails_alone(db, caplog):
    """A stored window length out of range (a restore, an edit) is that watch's own error, as it always was: the pass
    goes on to the others and logs it."""
    import logging

    from sqlalchemy import text

    keep = {_art(db, strong=False, days_ago=1)}
    W.create_watch(db, name="bad", query="flood", threshold=1, window_days=7)
    W.create_watch(db, name="good", query="flood", threshold=1, window_days=7)
    db.execute(text("UPDATE watches SET window_days = 10000000 WHERE name = 'bad'"))
    db.commit()
    with caplog.at_level(logging.WARNING, logger=W.__name__):
        fired = W.evaluate_watches(db)
    db.commit()
    assert [f["name"] for f in fired] == ["good"] and set(fired[0]["article_ids"]) == keep
    assert all(w["last_evaluated_at"] is not None for w in W.list_watches(db))
    assert any("could not be evaluated" in r.getMessage() for r in caplog.records)


def test_the_watches_of_one_length_run_together_and_fire_in_listed_order(db, monkeypatch):
    """One window is held at a time: a pass over 7, 60, 7, 60 builds each length's window once and drops it before the
    next is built; the firings still come back in the order the watches are listed."""
    for _ in range(2):
        _art(db, strong=False, days_ago=1)
    for name, days in (("a", 7), ("b", 60), ("c", 7), ("d", 60)):
        W.create_watch(db, name=name, query="flood", threshold=1, window_days=days)
    db.commit()
    alive: list[int] = []
    built: list[datetime] = []
    real_window, real_init = W._PassWindows.window, W._DateWindow.__init__

    def spy(self, session, cutoff_naive):
        alive.append(len(self.by_cutoff))
        return real_window(self, session, cutoff_naive)

    def count(self, session, cutoff_naive, undated):
        built.append(cutoff_naive)
        real_init(self, session, cutoff_naive, undated)

    monkeypatch.setattr(W._PassWindows, "window", spy)
    monkeypatch.setattr(W._DateWindow, "__init__", count)
    fired = W.evaluate_watches(db)
    db.commit()
    assert [f["name"] for f in fired] == ["a", "b", "c", "d"]
    assert len(built) == 2 and max(alive) <= 1, (built, alive)


def test_a_window_reaching_back_before_the_year_1000_still_counts(db):
    """A stored length of 600,000 days puts the cutoff in a three-digit year: the text bounds stay zero-padded, so a
    modern date still sorts inside the window."""
    from sqlalchemy import text

    keep = {_art(db, strong=False, days_ago=1), _art(db, strong=False, days_ago=400)}
    W.create_watch(db, name="long", query="flood", threshold=1, window_days=7)
    db.execute(text("UPDATE watches SET window_days = 600000"))
    db.commit()
    fired = W.evaluate_watches(db)
    assert len(fired) == 1 and set(fired[0]["article_ids"]) == keep, fired
    assert W._stored_text(datetime(500, 1, 2), -1) == "0500-01-01 00:00:00"
    assert W._stored_text(datetime.min, -1) == "0001-01-01 00:00:00"


def test_unreadable_date_indexes_are_tried_and_logged_once_a_pass(db, monkeypatch, caplog):
    import logging
    import sqlite3

    _art(db, strong=False, days_ago=1)
    for name, days in (("a", 7), ("b", 60)):
        W.create_watch(db, name=name, query="flood", threshold=1, window_days=days)
    db.commit()
    tries: list[int] = []

    def broken(self, session, cutoff_naive, undated):
        tries.append(1)
        raise sqlite3.DatabaseError("database disk image is malformed")

    monkeypatch.setattr(W._DateWindow, "__init__", broken)
    with caplog.at_level(logging.WARNING, logger=W.__name__):
        fired = W.evaluate_watches(db)
    assert [f["name"] for f in fired] == ["a", "b"]
    assert len(tries) == 1 and sum("read their rows instead" in r.getMessage() for r in caplog.records) == 1


def test_the_shortest_windows_run_first(db, monkeypatch):
    """Shortest windows first, and within one length the listed order (the sort is stable)."""
    _art(db, strong=False, days_ago=1)
    for name, days in (("year", 365), ("day", 1), ("week", 7), ("day2", 1)):
        W.create_watch(db, name=name, query=f"flood {name}", threshold=1, window_days=days)
    db.commit()
    ran: list[str] = []
    real = W._recent_matching

    def spy(session, query, window_days, matcher, adv=None, **kw):
        ran.append(query.split()[1])
        return real(session, query, window_days, matcher, adv, **kw)

    monkeypatch.setattr(W, "_recent_matching", spy)
    W.evaluate_watches(db)
    assert ran == ["day", "day2", "week", "year"], ran


def test_the_firing_cap_is_what_the_analysis_window_opens():
    """The set a surface names is the set it opens: the firing keeps exactly as many ids as openAnalysisForIds keeps."""
    import re
    from pathlib import Path

    js = (Path(__file__).resolve().parents[1] / "src" / "static" / "app-analysis.js").read_text(encoding="utf-8")
    kept = re.search(r"function openAnalysisForIds\(ids, label, prov, lens\) \{\s+_anSpawn\(\{kind: \"ids\", "
                     r"ids: Array\.isArray\(ids\) \? ids\.slice\(0, (\d+)\)", js)
    assert kept and int(kept.group(1)) == W._MAX_FIRING_IDS
    from src.analytics import alerts

    assert alerts._ANALYSIS_OPENS == W._MAX_FIRING_IDS


def test_new_since_the_last_firing_is_exact_past_500_matches(db, monkeypatch):
    """Row 1146: a watch with more matches than the 500 remembered ids neither re-fires nor counts old articles as new
    when nothing was ingested since it fired; one article ingested since is one new."""
    monkeypatch.setattr(W, "_MAX_SEEN", 3)
    for _ in range(8):
        _art(db, strong=False, days_ago=1)
    first = _fire(db, "flood", threshold=1)
    assert first[0]["new_articles"] == 8
    assert W.evaluate_watches(db) == []  # nothing new: no second firing (it fired every pass before)
    db.commit()
    _art(db, strong=False, days_ago=0)
    again = W.evaluate_watches(db)
    assert again[0]["n_articles"] == 9 and again[0]["new_articles"] == 1, again


def test_a_watch_asked_a_different_question_counts_everything_as_new(db):
    for _ in range(3):
        _art(db, strong=False, days_ago=1)
    _fire(db, "flood", threshold=1)
    wid = W.list_watches(db)[0]["id"]
    W.update_watch(db, wid, query="flood")  # the same question: the mark stays
    db.commit()
    assert W.evaluate_watches(db) == []
    W.update_watch(db, wid, query="report OR flood")
    db.commit()
    fired = W.evaluate_watches(db)
    assert fired and fired[0]["new_articles"] == fired[0]["n_articles"] == 3, fired



def test_an_article_released_from_quarantine_after_a_firing_is_not_new(db):
    """Row 1146: "new" means ingested after the last firing, so an older article that newly matches does not re-fire."""
    from sqlalchemy import text

    ids = [_art(db, strong=False, days_ago=1) for _ in range(3)]
    db.execute(text("UPDATE articles SET quarantined = 1 WHERE id = :i"), {"i": ids[-1]})
    db.commit()
    assert _fire(db, "flood", threshold=1)[0]["n_articles"] == 2
    db.execute(text("UPDATE articles SET quarantined = 0 WHERE id = :i"), {"i": ids[-1]})
    db.commit()
    assert W.evaluate_watches(db) == []


def test_a_new_article_that_reuses_a_deleted_id_is_new(db):
    """Article ids are not AUTOINCREMENT: after the newest are deleted, the next article can take an id at or below the
    mark. The pass after the delete lowers the mark to the store's top, so the article that reuses the id is new."""
    from sqlalchemy import text

    ids = [_art(db, strong=False, days_ago=1) for _ in range(4)]
    assert _fire(db, "flood", threshold=1)[0]["new_articles"] == 4
    db.execute(text("DELETE FROM articles WHERE id IN (:a, :b)"), {"a": ids[2], "b": ids[3]})
    db.commit()
    assert W.evaluate_watches(db) == []  # nothing new; the mark comes down to the store's top
    db.commit()
    reused = _art(db, strong=False, days_ago=0)
    assert reused <= ids[3]
    again = W.evaluate_watches(db)
    assert again and again[0]["new_articles"] == 1, again


def test_an_article_ingested_ahead_of_the_clock_is_new_once(db):
    """New is decided by ids, never by comparing an ingest time with the firing's: an article whose ingest time is ahead
    of the clock (a clock corrected since, a merged article) is new once, then not again."""
    _art(db, strong=False, days_ago=1)
    _art(db, strong=False, days_ago=1, created_days_ago=-1)  # ingested "tomorrow"
    assert _fire(db, "flood", threshold=1)[0]["new_articles"] == 2
    for _ in range(3):
        assert W.evaluate_watches(db) == []
        db.commit()


def test_unreadable_stored_ids_and_refused_stored_filters_block_nothing(db):
    from sqlalchemy import text

    _art(db, strong=False, days_ago=1)
    W.create_watch(db, name="W", query="flood", threshold=1, window_days=7)
    W.create_watch(db, name="V", query="flood", threshold=1, window_days=7)
    db.commit()
    db.execute(text("UPDATE watches SET last_seen_ids = '[1e400]' WHERE name = 'W'"))
    db.commit()
    assert {f["name"] for f in W.evaluate_watches(db)} == {"W", "V"}  # one bad row ends nothing: read as no mark
    db.commit()
    wid = next(w["id"] for w in W.list_watches(db) if w["name"] == "W")
    deep = '{"langs":' + "[" * 100000 + "]" * 100000 + "}"
    for bad in ('{"near": -5}', '{"near": 1e400}', '{"langs": 5}', '{"published_from": {"a": 1}}', deep):
        W.evaluate_watches(db)  # each spelling starts from a watch with a mark
        db.commit()
        assert db.get(W.Watch, wid).last_seen_ids is not None
        db.execute(text("UPDATE watches SET filters = :f WHERE name = 'W'"), {"f": bad})  # today's rules refuse it
        db.commit()
        W.update_watch(db, wid, filters={"langs": ["en"]})  # valid filters replace it; the old value refuses nothing
        db.commit()
        assert W.watch_filters(db.get(W.Watch, wid)).langs == ["en"], bad[:30]
        assert db.get(W.Watch, wid).last_seen_ids is None, bad[:30]  # a change of question
    # A refused set the watch reads as the default compares as the default: re-saving the default keeps the mark.
    W.evaluate_watches(db)
    db.commit()
    db.execute(text("""UPDATE watches SET filters = '{"near": -5}' WHERE name = 'W'"""))
    db.commit()
    assert W.watch_filters(db.get(W.Watch, wid)).is_default
    W.update_watch(db, wid, filters={"near": W.watch_filters(db.get(W.Watch, wid)).near})  # the NEAR it ran with
    db.commit()
    assert db.get(W.Watch, wid).last_seen_ids is not None
    # A stored set the reader cannot read at all compares as a change, even against the default.
    W.evaluate_watches(db)
    db.commit()
    db.execute(text("""UPDATE watches SET filters = '{"langs": 5}' WHERE name = 'W'"""))
    db.commit()
    W.update_watch(db, wid, filters={})
    db.commit()
    assert db.get(W.Watch, wid).last_seen_ids is None
    # A refused set naming no NEAR, read as the default with the reader's preference: re-saving the default keeps it.
    W.evaluate_watches(db)
    db.commit()
    db.execute(text("""UPDATE watches SET filters = '{"words_min": -3}' WHERE name = 'W'"""))
    db.commit()
    W.update_watch(db, wid, filters={})
    db.commit()
    assert db.get(W.Watch, wid).last_seen_ids is not None
    for odd in ('"987"', '{"5": 1}', '[true, 1.9]', '[-1]', '[99999999999999999999]'):
        assert W._id_list(odd) == [], odd  # shapes no writer of ours stores read as no ids
    assert W._id_list("[3, 1]") == [3, 1]


def test_a_refused_stored_near_compares_as_the_near_the_watch_ran_with(db, monkeypatch):
    """watch_filters keeps the grammar's NEAR when the stored set names one (even a refused one) and applies the
    reader's preference otherwise; the comparison follows it whatever the preference is."""
    from sqlalchemy import text

    from src.api import search_filters

    monkeypatch.setattr(search_filters, "_near_preference", lambda: 9)
    _art(db, strong=False, days_ago=1)
    W.create_watch(db, name="W", query="flood", threshold=1, window_days=7)
    db.commit()
    wid = W.list_watches(db)[0]["id"]

    def stored_refused_then(filters):
        W.evaluate_watches(db)
        db.commit()
        db.execute(text("""UPDATE watches SET filters = '{"near": -5}'"""))
        db.commit()
        ran = W.watch_filters(db.get(W.Watch, wid)).near
        W.update_watch(db, wid, filters=filters)
        db.commit()
        return ran, db.get(W.Watch, wid).last_seen_ids

    ran, mark = stored_refused_then({"near": 10})
    assert ran == 10 and mark is not None  # the same NEAR it ran with: the same question
    ran, mark = stored_refused_then({})
    assert ran == 10 and mark is None  # now the preference (9): a different question
    assert W.watch_filters(db.get(W.Watch, wid)).near == 9  # the preference the watch now runs with


def test_a_firing_stored_by_an_older_version_opens_its_latest_and_says_so(db, monkeypatch):
    import json

    from src.database.models import WatchMatch

    monkeypatch.setattr(W, "_MAX_FIRING_IDS", 3)
    ids = [_art(db, strong=False, days_ago=1) for _ in range(5)]
    _fire(db, "flood", threshold=1)
    wid = W.list_watches(db)[0]["id"]
    m = db.query(WatchMatch).filter(WatchMatch.watch_id == wid).one()
    m.article_ids = json.dumps(sorted(ids))  # oldest first, longer than the cap, n == len(ids): an older version's row
    m.n_articles = 5
    db.commit()
    h = W.watch_history(db, wid)[0]
    assert h["article_ids"] == sorted(ids, reverse=True)[:3] and h["ids_capped"] is True
    assert W.recent_fired_watches(db)[0]["article_ids"] == sorted(ids, reverse=True)[:3]


def test_changed_filters_clear_the_mark_and_the_same_filters_keep_it(db):
    for _ in range(3):
        _art(db, strong=False, days_ago=1)
    W.create_watch(db, name="W", query="flood", threshold=1, window_days=7, filters={"langs": ["en"]})
    db.commit()
    assert W.evaluate_watches(db)
    db.commit()
    wid = W.list_watches(db)[0]["id"]
    W.update_watch(db, wid, filters={"langs": ["en"]})
    db.commit()
    assert W.evaluate_watches(db) == []
    W.update_watch(db, wid, filters={"langs": ["en"], "source_ids": [1]})
    db.commit()
    fired = W.evaluate_watches(db)
    assert fired and fired[0]["new_articles"] == 3, fired


def test_a_merged_watch_starts_without_the_other_corpus_mark():
    """The incoming corpus's article ids mean nothing here; its highest would be the merged watch's "new" mark."""
    from pathlib import Path

    merge = (Path(__file__).resolve().parents[1] / "src" / "backup" / "merge.py").read_text(encoding="utf-8")
    assert '" i.last_evaluated_at, i.last_matched_at, NULL, i.filters"' in merge



def test_filters_stored_in_another_form_re_saved_keep_the_mark(db):
    from sqlalchemy import text

    for _ in range(2):
        _art(db, strong=False, days_ago=1)
    W.create_watch(db, name="W", query="flood", threshold=1, window_days=7, filters={"langs": ["en"]})
    db.commit()
    assert W.evaluate_watches(db)
    db.commit()
    db.execute(text("""UPDATE watches SET filters = '{ "langs" : [ "en" ] }'"""))  # an older writer's spelling
    db.commit()
    wid = W.list_watches(db)[0]["id"]
    W.update_watch(db, wid, filters={"langs": ["en"]})
    db.commit()
    assert W.evaluate_watches(db) == []  # the same question: the mark stays
    db.execute(text("""UPDATE watches SET filters = '["x"]'"""))  # not an object: never raises
    db.commit()
    W.update_watch(db, wid, filters={"langs": ["en"]})
    db.commit()
    # Stored text that is not an object is read as the default filter set (watch_filters), so re-saving the
    # default set is the same question and keeps the mark.
    assert len(W.evaluate_watches(db)) == 1  # '["x"]' to a real filter set was a change: everything is new again
    db.commit()
    for stored in ("null", "[]", "not json"):
        db.execute(text("UPDATE watches SET filters = :f"), {"f": stored})
        db.commit()
        W.update_watch(db, wid, filters={})
        db.commit()
        assert W.evaluate_watches(db) == [], stored
        db.commit()
        W.update_watch(db, wid, filters={"langs": ["en"]})  # back to a real filter set for the next spelling
        db.commit()
        assert len(W.evaluate_watches(db)) == 1  # a real change of question: everything it matches is new again
        db.commit()


def test_a_failing_watch_still_has_its_mark_lowered(db, monkeypatch):
    from sqlalchemy import text

    ids = [_art(db, strong=False, days_ago=1) for _ in range(3)]
    _fire(db, "flood", threshold=1)
    db.execute(text("DELETE FROM articles WHERE id = :i"), {"i": ids[-1]})
    db.commit()

    def broken(*a, **k):
        raise RuntimeError("this watch's own error")

    monkeypatch.setattr(W, "_recent_matching", broken)
    W.evaluate_watches(db)
    db.commit()
    w = db.query(W.Watch).one()
    assert max(W._id_list(w.last_seen_ids)) == ids[-2]


def test_the_alert_strip_counts_what_each_watch_opens_of_its_tier(db, monkeypatch):
    from src.analytics import alerts

    monkeypatch.setattr(alerts, "_ANALYSIS_OPENS", 3)
    fired = [
        {"id": 1, "name": "big", "query": "a", "n_articles": 3, "article_ids": [10, 11, 12], "ids_capped": False},
        {"id": 2, "name": "small", "query": "b", "n_articles": 2, "article_ids": [1, 2], "ids_capped": False},
        {"id": 3, "name": "mixed", "query": "c", "n_articles": 2, "article_ids": [12, 3], "ids_capped": False},
    ]
    monkeypatch.setattr(W, "recent_fired_watches", lambda *a, **k: fired)
    tier = alerts.compute_alerts(db, snapshot={})["tiers"]["watch"]
    by = {w["name"]: w for w in tier["watches"]}
    assert tier["article_ids"][:3] == [12, 11, 10]
    assert (by["big"]["n_opened"], by["big"]["ids_capped"]) == (3, False)
    assert (by["small"]["n_opened"], by["small"]["ids_capped"]) == (0, True)
    assert (by["mixed"]["n_opened"], by["mixed"]["ids_capped"]) == (1, True)
    assert not any("_ids" in w for w in tier["watches"])


def test_the_severity_alert_card_opens_and_says_the_latest_of_a_large_tier(db, monkeypatch):
    from src.analytics import alerts
    from src.briefing import producers

    monkeypatch.setattr(alerts, "_ANALYSIS_OPENS", 2)
    fired = [{"id": 1, "name": "w", "query": "a", "n_articles": 4, "article_ids": [4, 3, 2, 1], "ids_capped": False}]
    monkeypatch.setattr(W, "recent_fired_watches", lambda *a, **k: fired)
    cards = [c for c in producers.severity_alerts(db) if c.signal.get("tier") == "watch"]
    assert cards and cards[0].article_ids == [4, 3]
    assert cards[0].caveat.endswith("It opens the latest 2 ingested of the articles behind this tier.")


# --- simple mode opens at most 500 per request, and says its own count ------------------------------------------------


def _simple(card: dict, field_or_row: str) -> str:
    import json
    import shutil
    import subprocess

    from tests.js_source_helper import function_source, read_static

    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    js = read_static("simple/simple.js")
    prog = (
        "var MAX_IDS = 500;\nvar OPENS_ROW = 'Articles the card opens (the latest ingested)';\n"
        "const fmtInt = (x) => new Intl.NumberFormat('en').format(x);\n"
        "const t = (s, v) => String(s).replace(/\\{(\\w+)\\}/g, (m, k) => (v && v[k] != null ? String(v[k]) : m));\n"
        "const tf = t;\n"
        + function_source(js, "opensHere") + "\n" + function_source(js, "frameVars") + "\n"
        + function_source(js, "cardText") + "\n" + function_source(js, "mathValue") + "\n"
        + f"const c = {json.dumps(card)};\n"
        + (
            "process.stdout.write(JSON.stringify(c.trigger.math.map((m) => mathValue(c, m)).join('|')));\n"
            if field_or_row == "math"
            else f"process.stdout.write(JSON.stringify(cardText(c, {json.dumps(field_or_row)})));\n"
        )
    )
    out = subprocess.run([node, node_file(prog)], capture_output=True, text=True, encoding="utf-8", check=True).stdout
    return json.loads(out)


def test_simple_mode_states_the_count_it_opens_not_the_full_views(db, monkeypatch):
    from src.briefing import producers

    monkeypatch.setattr(W, "_MAX_FIRING_IDS", 600)
    for _ in range(700):
        _art(db, strong=False, days_ago=1)
    _fire(db, "flood", threshold=1)
    card = producers.watch_matches(db)[0]
    assert len(card.article_ids) == 600 and card.n == 700
    data = {"article_ids": card.article_ids, "i18n": card.i18n, "trigger": card.trigger}
    caveat = _simple(data, "caveat")
    assert caveat.endswith("opens the latest 500 ingested."), caveat  # the 500 simple mode opens, never 600
    math = _simple(data, "math").split("|")
    labels = [row["label"] for row in card.trigger["math"]]
    assert math[labels.index("Articles the card opens (the latest ingested)")] == "500"
    # A card that opens fewer than 500 states its own figure, written the page language's way.
    small = {"article_ids": [3, 2], "i18n": {"caveat": [{"t": "{a} of {opened}", "v": {"a": 12345, "opened": 2}}]}}
    assert _simple(small, "caveat") == "12,345 of 2"


def test_simple_mode_joins_sentences_without_a_space_after_a_full_width_stop():
    card = {"i18n": {"caveat": [{"t": "一。", "v": {}}, {"t": "二。", "v": {}}, {"t": "three.", "v": {}}]}}
    assert _simple(card, "caveat") == "一。二。three."
    card = {"i18n": {"caveat": [{"t": "One.", "v": {}}, {"t": "Two.", "v": {}}]}}
    assert _simple(card, "caveat") == "One. Two."
