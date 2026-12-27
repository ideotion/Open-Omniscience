"""The task manager's live statistics (R1256): what each figure counts, and what it refuses to say."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from src.database.models import Base, Source
from src.monitoring import live_stats as ls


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
    engine = create_engine("sqlite://")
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
    assert step["eta_seconds"] == pytest.approx(750 * 120 / 250 - 100)
    ls.import_step("keywords", 1000, 1000)  # the last batch: the step is over
    assert _groups()["import"]["step"] is None
    row = _rows("import")["import_keywords"]
    assert row["now"] is None and row["avg"] == 100 and row["total"] == 200


def test_the_merge_reports_its_batches_and_clears_its_step(clock, monkeypatch):
    from src.backup import merge

    seen = []
    monkeypatch.setattr(ls, "import_batch", lambda table, rows, seconds: seen.append((table, rows, seconds >= 0)))
    con = sqlite3.connect(":memory:")
    con.execute("CREATE TABLE articles (id INTEGER PRIMARY KEY)")
    con.execute("CREATE TABLE merged_rows (batch_id, table_name, row_id)")
    assert merge._insert_window(con, 1, "articles", "INSERT INTO articles VALUES (1), (2), (3)") == 3
    assert seen == [("articles", 3, True)]
    ls.import_step("articles", 0, 10)
    with pytest.raises(ZeroDivisionError), merge._step_watch(con, 1, 1, "articles", None, None, None):
        raise ZeroDivisionError
    assert ls._read_step() is None


def test_a_model_download_counts_what_arrives(clock):
    ls.model_progress("one", 5_000, 60_000)  # resumed: what it already had is not a download
    assert ls._RATES["bytes_model"].read()["total"] == 0
    ls.model_progress("one", 11_000, 60_000)
    ls.model_progress("one", 8_000, 60_000)  # Ollama takes a part back and fetches it again
    ls.model_progress("one", 11_000, 60_000)
    assert ls._RATES["bytes_model"].read()["total"] == 9_000
    assert _rows("downloads")["bytes_model"]["eta_seconds"] == pytest.approx(49_000 * 60 / 9_000)
    clock.t += 21
    assert _rows("downloads")["bytes_model"]["eta_seconds"] is None  # no line for 20 s: no countdown
    ls.model_progress("two", 700, 900)
    assert ls._RATES["bytes_model"].read()["total"] == 9_000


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
    source = Path(ls.__file__).read_text(encoding="utf-8")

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
    assert [g["key"] for g in got["groups"]] == ["collection", "engine", "downloads", "import", "machine"]
