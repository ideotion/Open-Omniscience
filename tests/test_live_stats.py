"""The task manager's live statistics (R1256): what each figure counts, and what it refuses to say."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest
from sqlalchemy.orm import sessionmaker

from src.database.models import Base, Source
from src.monitoring import live_stats as ls
from tests._app_engine import app_sqlite_engine


class Clock:
    def __init__(self) -> None:
        self.t = 1200.0  # a whole minute, so the tests' minutes start where they say

    def __call__(self) -> float:
        return self.t


@pytest.fixture
def clock(monkeypatch):
    c = Clock()
    monkeypatch.setattr(ls, "_clock", c)
    ls._reset()
    yield c
    monkeypatch.undo()
    ls._reset()


def _groups() -> dict:
    return {g["key"]: g for g in ls.snapshot()["groups"]}


def _rows(group: str) -> dict:
    return {r["key"]: r for r in _groups()[group]["rows"]}


def test_the_last_minute_the_average_while_active_and_the_highest(clock):
    r = ls._RATES["articles_stored"]
    assert r.read() == {"now": 0, "avg": None, "max": 0, "total": 0, "trend": [0]}
    for _ in range(60):  # one article a second for a minute
        ls.bump("articles_stored")
        clock.t += 1
    assert r.read()["now"] == 59  # the first one is 60 seconds old
    assert r.read()["max"] == 60
    clock.t += 600  # idle: the window empties, the average does not move
    ls.bump("articles_stored", 10)
    got = r.read()
    assert (got["now"], got["avg"], got["max"], got["total"]) == (10, 60, 60, 70)
    clock.t += 60
    assert r.read()["avg"] == 35  # two active minutes: 60 and 10; the ten idle ones are left out


def test_the_window_is_exact_across_long_gaps(clock):
    ls.bump("fetches_failed", 5)
    for gap, want in ((59, 5), (1, 0), (ls._SLOTS * 3, 0)):
        clock.t += gap
        assert ls._RATES["fetches_failed"].read()["now"] == want
    ls.bump("fetches_failed", 2)
    assert ls._RATES["fetches_failed"].read() | {"trend": 0} == {"now": 2, "avg": 5, "max": 5, "total": 7, "trend": 0}


def test_the_trend_is_the_same_sixty_second_figure_over_fifteen_minutes(clock):
    for _ in range(1200):
        ls.bump("articles_stored")
        clock.t += 1
    trend = ls._RATES["articles_stored"].read()["trend"]
    assert len(trend) == 90
    assert trend[:-1] == [60] * 89 and trend[-1] == 59


def test_a_speed_is_bytes_per_second_over_the_minute(clock):
    for _ in range(120):
        ls.bump("bytes_map", 3_000_000)
        clock.t += 1
    row = _rows("downloads")["bytes_map"]
    assert row["unit"] == "bytes_per_second"
    assert row["max"] == 3_000_000 and row["avg"] == 3_000_000
    assert row["now"] == pytest.approx(3_000_000, rel=0.02)


def _session():
    engine = app_sqlite_engine()
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    ls.register(factory)
    ls.register(factory)  # twice is once
    return factory()


def test_staged_counts_wait_for_the_commit_and_a_rollback_drops_them(clock):
    with _session() as s:
        read = ls._RATES["sources_new"].read
        s.add(Source(name="A", domain="a.example"))
        s.flush()
        assert read()["total"] == 0
        s.rollback()
        s.commit()
        assert read()["total"] == 0
        with s.begin_nested():
            s.add(Source(name="B", domain="b.example"))
        assert read()["total"] == 0  # a released savepoint is not a commit
        s.commit()
        assert read()["total"] == 1
        s.commit()
        assert read()["total"] == 1
        with pytest.raises(ZeroDivisionError), s.begin_nested():
            s.add(Source(name="C", domain="c.example"))
            s.flush()
            raise ZeroDivisionError
        with s.begin_nested():
            with s.begin_nested():
                s.add(Source(name="D", domain="d.example"))
            s.add(Source(name="E", domain="e.example"))
        s.commit()
        assert read()["total"] == 3  # D and E; C was taken back


def test_a_session_that_closes_without_a_commit_counts_nothing(clock):
    s = _session()
    ls.stage(s, articles_analysed=1)
    s.connection()
    s.close()
    s.connection()
    s.commit()
    assert ls._RATES["articles_analysed"].read()["total"] == 0


def test_the_app_session_factory_is_registered():
    from sqlalchemy import event

    from src.database.session import SessionLocal

    assert event.contains(SessionLocal, "after_commit", ls._on_commit)


def test_counting_never_raises(clock):
    ls.bump("no_such_counter")
    ls.bump("articles_stored", None)
    ls.stage(object(), articles_stored=1)
    ls.model_progress("f", "x", None)


def test_an_import_is_read_by_its_batches(clock):
    row = _rows("import")["import_keywords"]
    assert row["now"] is None and row["why"] == ls.WHY_NO_IMPORT
    ls.import_step("keywords", 0, 1000)
    row = _rows("import")["import_keywords"]
    assert row["now"] is None and row["why"] == ls.WHY_FIRST_BATCH
    clock.t += 120
    ls.import_batch("keywords", 200, 120)  # one batch of two minutes
    ls.import_step("keywords", 250, 1000)
    row = _rows("import")["import_keywords"]
    assert row["now"] == 100
    clock.t += 100  # inside the next batch: the last one's speed, not zero
    assert _rows("import")["import_keywords"]["now"] == 100
    step = _groups()["import"]["step"]
    assert (step["label"], step["done"], step["total"]) == ("Filing keywords", 250, 1000)
    assert step["eta_seconds"] == pytest.approx(750 * 120 / 250 - 100) and step["late"] is False
    clock.t += 3600  # this batch has used up all the time the last ones promised: not known, and never "0 s left"
    step = _groups()["import"]["step"]
    assert step["eta_seconds"] is None and step["late"] is True
    ls.import_step("keywords", 1000, 1000)  # the last batch: the step is over
    assert _groups()["import"]["step"] is None
    row = _rows("import")["import_keywords"]
    assert row["trend"] == []
    assert row["now"] is None and row["avg"] == 100 and row["total"] == 200


def test_a_second_import_is_not_read_by_the_first(clock):
    ls.import_step("articles", 0, 1000)
    ls.import_batch("articles", 1000, 60)
    ls.import_step(None)
    clock.t += 600
    ls.import_step("articles", 0, 1000)
    row = _rows("import")["import_articles"]
    assert row["now"] is None and row["why"] == ls.WHY_FIRST_BATCH
    ls.import_batch("articles", 20, 0.005)  # too short to be a speed
    row = _rows("import")["import_articles"]
    assert row["now"] is None and row["max"] == 1000 and row["total"] == 1020


def test_record_numbers_with_gaps_give_no_time_left(clock):
    ls.import_step("article_links", 0, 10_000)
    clock.t += 10
    ls.import_step("article_links", 100, 10_000, 100)
    assert _groups()["import"]["step"]["eta_seconds"] == pytest.approx(990)
    ls.import_step("article_links", 5_000, 10_000, 100)
    assert _groups()["import"]["step"]["eta_seconds"] is None


def test_the_average_leaves_idle_time_out_but_not_for_the_machine(clock):
    for name in ("sources_reading", "mem_app"):
        for v in (0, 0, 0, 10):
            ls._GAUGES[name].put(v)
    assert ls._GAUGES["sources_reading"].read()["avg"] == 10
    assert ls._GAUGES["mem_app"].read()["avg"] == 2.5


def test_an_old_reading_is_not_shown_as_now(clock):
    assert _rows("machine")["disk_read"]["why"] == ls.WHY_NO_READING  # its first turn has not come
    ls._GAUGES["sources_reading"].put(7)
    ls._GAUGES["mem_app"].put(5)
    assert _rows("collection")["sources_reading"]["now"] == 7
    clock.t += 600
    row = _rows("collection")["sources_reading"]
    assert row["now"] is None and row["why"] == ls.WHY_NO_READING
    assert _rows("machine")["mem_app"]["why"] == ls.WHY_NO_READING
    assert _rows("machine")["disk_read"]["why"] == ls.WHY_SYSTEM  # never once: this computer does not report it


def test_a_failed_download_is_counted_and_a_refusal_or_a_stop_is_not(clock):
    import requests

    import src.ingest as ing

    total = lambda: ls._RATES["fetches_failed"].read()["total"]  # noqa: E731 - read after each case

    def run(exc, during=lambda: None):
        @ing._counts_failures
        def fetch():
            during()
            raise exc

        before = total()
        with pytest.raises(type(exc)):
            fetch()
        return total() - before

    failed = [ing.FetchFailed("HTTP 500"), requests.exceptions.ChunkedEncodingError("cut")]
    refused = [ing.BlockedTarget("x"), ing.RedirectOutOfScope("x"), ing.RobotsDisallowed("x"), ing.RobotsUnavailable("x")]
    assert [run(e) for e in failed] == [1, 1]
    assert [run(e) for e in refused] == [0, 0, 0, 0]

    def stop():  # engaged and cleared again before the failure arrives
        ing.activate_kill_switch()
        ing.clear_kill_switch()

    assert run(ing.FetchFailed("cut by the stop"), stop) == 0


@pytest.mark.parametrize(("answer", "want"), [(503, 1), (403, 0), ("down", 1)])
def test_a_robots_txt_that_fails_counts_once_and_its_remembered_answer_does_not(clock, monkeypatch, answer, want):
    import requests

    import src.ingest as ing

    def robots(*a, **k):
        if answer == "down":
            raise requests.ConnectionError("down")
        return answer, ""

    monkeypatch.setattr(ing, "robots_get", robots)
    monkeypatch.setattr(ing, "_robots_persist_enabled", lambda: False)
    f = ing.EthicalFetcher()
    monkeypatch.setattr(f, "_guard_target", lambda host: None)
    for _ in range(3):
        with pytest.raises(ing.RobotsUnavailable):
            f.fetch("https://a.example/x")
    assert ls._RATES["fetches_failed"].read()["total"] == want


def test_a_gap_ahead_leaves_the_steps_progress_unmeasured(clock):
    import bisect

    def after(ids):
        return lambda past: ids[i] if (i := bisect.bisect_right(ids, past)) < len(ids) else None

    dense, thinned = list(range(1, 100_001)), list(range(1, 100_001, 3))
    holed = list(range(1, 5_001)) + list(range(1_000_001, 1_005_001))
    assert [ls.any_gap(after(ids), 0, ids[-1]) for ids in (dense, thinned, holed)] == [False, False, True]
    assert ls.any_gap(lambda past: 1 // 0, 0, 10) is True
    ls.import_step("keywords", 0, 1_005_000, gaps=True)
    clock.t += 30
    ls.import_step("keywords", 1_000, 1_005_000, 1_000)
    step = _groups()["import"]["step"]
    assert step["done"] is None and step["eta_seconds"] is None


def test_the_fetcher_counts_a_host_that_does_not_resolve(clock, monkeypatch):
    import socket

    import src.ingest as ing

    def nowhere(*a, **k):
        raise socket.gaierror(socket.EAI_NONAME, "no such name")

    monkeypatch.setattr(ing.socket, "getaddrinfo", nowhere)
    with pytest.raises(ing.FetchError):
        ing.EthicalFetcher().fetch("https://nowhere.example/a")
    assert ls._RATES["fetches_failed"].read()["total"] == 1


def test_a_new_session_factory_is_never_taken_for_one_that_is_gone(clock):
    import gc

    was = gc.isenabled()
    gc.disable()  # a factory's class goes later than the factory, whose address the next one then gets
    try:
        for _ in range(50):
            factory = sessionmaker()
            ls.register(factory)
            ls.register(factory)
            with factory() as s:
                assert list(s.dispatch.after_commit).count(ls._on_commit) == 1
                assert list(s.dispatch.after_transaction_end).count(ls._on_transaction_end) == 1
            del factory, s
    finally:
        if was:
            gc.enable()


def test_the_names_found_include_places(clock):
    from src.analytics.extract import BaselineExtractor
    from src.analytics.store import index_article
    from src.database.models import Article

    with _session() as s:
        src = Source(name="A", domain="a.example")
        s.add(src)
        s.flush()
        body = "The minister flew from Paris to Berlin and then to Madrid. Paris, Berlin and Madrid signed the agreement. " * 5
        a = Article(url="https://a.example/1", canonical_url="https://a.example/1", source_id=src.id, title="Paris and Berlin",
                    content=body, hash="h1", language="en")
        s.add(a)
        s.commit()
        got = index_article(s, a, extractor=BaselineExtractor())
        assert got["places"] > 0
        assert ls._RATES["names_found"].read()["total"] >= got["places"]
        assert ls._RATES["articles_analysed"].read()["total"] == 1


def test_the_merge_reports_its_batches_and_clears_its_step(clock, monkeypatch):
    from src.backup import merge

    seen = []
    monkeypatch.setattr(ls, "import_batch", lambda table, rows, seconds: seen.append((table, rows, seconds)))
    monkeypatch.setattr(merge.time, "monotonic", lambda: clock.t)

    class SlowCommit(sqlite3.Connection):
        def execute(self, sql, *args):
            clock.t += 2 if sql == "COMMIT" else 0
            return super().execute(sql, *args)

    con = sqlite3.connect(":memory:", isolation_level=None, factory=SlowCommit)
    con.execute("ATTACH ':memory:' AS inc")
    for store in ("main", "inc"):
        con.execute(f"CREATE TABLE {store}.articles (id INTEGER PRIMARY KEY)")
    con.execute("CREATE TABLE merged_rows (batch_id, table_name, row_id)")
    con.execute("INSERT INTO inc.articles VALUES (1), (2), (3), (4), (5)")
    con.execute("BEGIN IMMEDIATE")

    def takes(seconds):
        return lambda lo, hi: setattr(clock, "t", clock.t + seconds)

    def copy():
        sql = "INSERT INTO main.articles SELECT i.id + (SELECT COUNT(*) FROM main.articles) * 10 FROM inc.articles i WHERE 1"
        return merge._insert_tracked(con, 1, "articles", sql + merge._WINDOW_MARK, src="articles",
                                     before_window=takes(4), after_window=takes(3))

    assert copy() == 5
    assert seen == [("articles", 5, None)]  # made in one go: counted, but its commit comes later, so it has no speed
    assert ls.step_now() is None  # and never left standing at 0 %
    monkeypatch.setattr(merge, "_window_ids_for", lambda *a: 2)
    seen.clear()
    assert copy() == 5
    # what a batch does before and after its insert, and its commit, are part of its time
    assert seen == [("articles", 2, 9), ("articles", 2, 9), ("articles", 1, 9)]
    ls.import_step("articles", 0, 10)
    with pytest.raises(ZeroDivisionError), merge._step_watch(con, 1, 1, "articles", None, None, None):
        raise ZeroDivisionError
    assert ls.step_now() is None


def test_a_model_download_counts_what_arrives(clock):
    ls.model_progress("one", 5_000, 60_000)  # resumed: what it already had is not a download
    assert ls._RATES["bytes_model"].read()["total"] == 0
    ls.model_progress("one", 11_000, 60_000)
    ls.model_progress("one", 8_000, 60_000)  # Ollama takes a part back and fetches it again
    ls.model_progress("one", 11_000, 60_000)
    assert ls._RATES["bytes_model"].read()["total"] == 9_000
    eta = lambda: _rows("downloads")["bytes_model"]["eta_seconds"]  # noqa: E731 - read five times below
    assert eta() is None  # nothing to go by yet
    clock.t += 10
    ls.model_progress("one", 21_000, 60_000)
    assert eta() == pytest.approx(39_000 * 10 / 19_000)  # the time since this file began, not a full minute
    ls.model_progress("one", 10**400, 10**401)  # no byte count: left out
    assert eta() == pytest.approx(39_000 * 10 / 19_000)
    clock.t += 21
    assert _rows("downloads")["bytes_model"]["eta_seconds"] is None  # no line for 20 s: no countdown
    ls.model_progress("two", 700, 900)
    assert ls._RATES["bytes_model"].read()["total"] == 19_000
    assert eta() is None  # a new file: the last one's speed is not its speed


def test_a_file_download_counts_what_arrives_through_a_stall_and_a_restart(clock):
    from src.ingest.download_rate import RateRegistry

    s = RateRegistry(live="bytes_map").start("x", 1_000)
    s.observe(3_000)
    s._clock = lambda: 1e9  # every sample has aged out
    s.observe(4_000)
    s.observe(500)  # began again from zero
    s.observe(700)
    assert ls._RATES["bytes_map"].read()["total"] == 2_000 + 1_000 + 200
    RateRegistry().start("y").observe(9)
    assert ls._RATES["bytes_map"].read()["total"] == 3_200


def test_what_cannot_be_measured_is_null_with_a_reason_and_never_zero(clock, monkeypatch):
    import src.api.jobs as jobs

    monkeypatch.setattr(jobs, "reindex_backlog_cached", lambda: {"available": False})
    owed = _rows("engine")["articles_owed"]
    assert owed["now"] is None and owed["why"]
    assert _rows("collection")["sources_waiting"]["now"] is None
    assert _rows("machine")["disk_read"]["now"] is None
    for g in ls.snapshot()["groups"]:
        for r in g["rows"]:
            assert (r["now"] is None) == bool(r.get("why")), r


def test_the_machine_readings(clock):
    pytest.importorskip("psutil")
    ls.tick()
    clock.t += 5
    ls.tick()
    rows = _rows("machine")
    assert rows["mem_app"]["now"] > 1_000_000
    assert 0 <= rows["cpu_app"]["now"] <= 100
    assert _rows("collection")["sources_reading"]["now"] == 0


def test_the_answer_holds_numbers_and_fixed_words_only(clock):
    """No title, address, search word or source name can be in it: every text is one of this module's own."""
    ls.model_progress("sha256:abc", 1, 2)
    text = json.dumps(ls.snapshot())
    assert "sha256" not in text
    source = "".join(p.read_text(encoding="utf-8") for p in (Path(ls.__file__), Path(ls.__file__).with_name("live_ai.py")))

    def words(node):
        if isinstance(node, dict):
            for k, v in node.items():
                if k in ("label", "why"):
                    yield v
                else:
                    yield from words(v)
        elif isinstance(node, list):
            for v in node:
                yield from words(v)

    for w in words(ls.snapshot()):
        assert f'"{w}"' in source


def test_the_route(clock):
    from fastapi.testclient import TestClient

    from src.api.main import app

    got = TestClient(app).get("/api/system/live-stats").json()
    assert [g["key"] for g in got["groups"]] == ["collection", "engine", "downloads", "import", "machine",
                                                "ai_speed", "ai_work", "ai_model", "ai_machine"]


def test_the_highest_machine_figure_is_a_minutes_mean_and_a_count_keeps_its_highest_reading(clock):
    g = ls._GAUGES["disk_write"]
    for v in [1.0] * 13 + [120.0] + [1.0] * 5:
        clock.t += 5
        g.put(v)
    got = g.read()
    assert got["max"] == got["now"] == pytest.approx(132 / 13)  # one burst of five seconds is not a minute
    waiting = ls._GAUGES["writes_waiting"]
    waiting.put(3)
    waiting.put(1)
    assert waiting.read()["max"] == 3


def test_a_copy_made_in_one_go_adds_to_the_total_and_to_no_speed(clock):
    ls.import_batch("articles", 40, None)
    row = _rows("import")["import_articles"]
    assert (row["now"], row["avg"], row["max"], row["total"]) == (None, None, None, 40)
    ls.import_step("articles", 0, 100)
    ls.import_batch("articles", 10, 2.0)
    row = _rows("import")["import_articles"]
    assert (row["now"], row["avg"], row["max"], row["total"]) == (300, 300, 300, 50)


def test_an_average_of_bursts_is_not_above_the_highest(clock):
    g = ls._GAUGES["disk_read"]
    for i in range(96):  # five seconds of reading every two minutes
        clock.t += 5
        g.put(60e6 if i % 24 == 0 else 0.0)
    got = g.read()
    assert 0 < got["avg"] <= got["max"]
    b = ls.Batches()
    b.add(5000, 0.5)  # a copy too short for a speed
    b.begin()
    b.add(100, 2.0)
    got = b.read(True)
    assert (got["now"], got["avg"], got["max"], got["total"]) == (3000, 3000, 3000, 5100)


def test_an_import_row_gives_a_reason_only_for_its_own_step(clock):
    why = lambda: [_rows("import")[k]["why"] for k in ("import_articles", "import_keywords")]  # noqa: E731 - read three times
    assert why() == [ls.WHY_NO_IMPORT] * 2
    ls.import_step("keywords", 0, 100)
    assert why() == [ls.NOT_MEASURED, ls.WHY_FIRST_BATCH]
    ls.import_step("article_links", 0, 100)
    assert why() == [ls.NOT_MEASURED] * 2


def test_the_first_seconds_after_the_start_are_no_highest_minute(clock):
    g = ls._GAUGES["disk_read"]
    g.put(120.0)
    assert (g.read()["max"], g.read()["avg"]) == (None, None)
    for _ in range(24):
        clock.t += 5
        g.put(1.0)
    got = g.read()
    assert 1 < got["max"] < 12 and got["avg"] <= got["max"]
