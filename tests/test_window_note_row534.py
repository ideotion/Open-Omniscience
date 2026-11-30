"""Row 534 (R877): while the re-index window is open, every keyword view that can be slow says so.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

* Each keyword endpoint adds ``"rebuilding": {"done": n, "total": m}`` while the window marker (``derived_meta``
  ``bulk_build_open``) is set: the drain job's own counts, ``{}`` when no drain runs, absent when the marker is not set.
* ``/api/insights/window-note`` answers from the marker alone, so the page shows the note before the figures arrive.
* A cached answer never carries a note from another time: the note is read on every request.
* The note's read takes no write lock, and a keyword view answers while the drain's writer holds the gate.
* The two strings ship x12, in the full UI and in simple mode.
"""

from __future__ import annotations

import json
import threading
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

import src.api.insights as insights_mod
from src.analytics import window_note
from src.analytics.bulk_build import BULK_BUILD_KEY
from src.analytics.extract import BaselineExtractor
from src.analytics.store import index_article
from src.api.main import app
from src.api.ratelimit import limiter
from src.database.models import Article, Base, DerivedMeta, Source
from src.database.session import get_db
from tests._app_engine import app_sqlite_engine

ROOT = Path(__file__).resolve().parents[1]
K1 = "Keyword figures are being rebuilt after an import; this view may take longer until that finishes."
K2 = "{done} of {total} imported articles analysed."
LANGS = ("en", "fr", "de", "es", "pt", "ru", "ar", "zh", "ja", "hi", "bn", "id")

#: Every keyword route that carries the field, with the query it is asked with.
ROUTES = [
    "/api/insights/keyword-stats?term=budget",
    "/api/insights/trend?term=budget&bucket=week",
    "/api/insights/associations?term=budget&min_cooccur=1",
    "/api/insights/graph?level=keyword&term=budget&hops=2",
    "/api/insights/context?term=budget",
    "/api/insights/top",
    "/api/insights/trending",
    "/api/insights/trending-windows",
]


@pytest.fixture()
def env(tmp_path, monkeypatch):
    from src.config import kv_store

    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 's.db'}")
    kv_store.kv_invalidate()
    engine = app_sqlite_engine(tmp_path / "s.db", future=True, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    TS = sessionmaker(bind=engine, future=True)

    def _db():
        db = TS()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = _db
    with TS() as s:
        s.add(Source(name="S", domain="x.test", country="fr"))
        s.commit()
        ex = BaselineExtractor()
        for i, t in enumerate([
            "The Senate debated sanctions on Russia over the federal budget crisis.",
            "Russia responded to the sanctions while the budget debate continued.",
            "Sanctions and the budget dominated the Senate session on Russia.",
        ]):
            a = Article(url=f"https://x.test/{i}", canonical_url=f"https://x.test/{i}", source_id=1, title="T",
                        content=t, hash=f"h{i}", language="en", published_at=datetime(2026, 11, 20, tzinfo=UTC),
                        created_at=datetime.now(UTC))
            s.add(a)
            s.commit()
            index_article(s, a, extractor=ex)
    monkeypatch.setattr(insights_mod, "_CACHE_TTL_S", 0)
    limiter.reset()
    with TestClient(app) as c:
        yield c, TS
    app.dependency_overrides.clear()
    limiter.reset()
    kv_store.kv_invalidate()


def _set_marker(TS, on: bool) -> None:
    with TS() as s:
        row = s.get(DerivedMeta, BULK_BUILD_KEY)
        if on and row is None:
            s.add(DerivedMeta(key=BULK_BUILD_KEY, value="2026-11-29T00:00:00+00:00\nix_mention_keyword_date"))
        elif not on and row is not None:
            s.delete(row)
        s.commit()


def _drain(monkeypatch, *, running: bool, done: int = 0, total: int = 0) -> None:
    def fake():
        return {"done": done, "total": total} if running and total > 0 else {}

    monkeypatch.setattr(window_note, "_drain_counts", fake)
    # Row 567: the note asks who rebuilds before it reads counts; the drain job is not really running in these tests.
    from src.analytics import bulk_build

    monkeypatch.setattr(bulk_build, "_running_rebuilder", lambda: "drain" if running else None)


@pytest.mark.parametrize("route", ROUTES)
def test_no_marker_no_field(env, route):
    c, TS = env
    _set_marker(TS, False)
    r = c.get(route)
    assert r.status_code == 200, r.text
    assert not r.json().get("rebuilding")


@pytest.mark.parametrize("route", ROUTES)
def test_marker_with_a_running_drain_carries_its_counts(env, monkeypatch, route):
    c, TS = env
    _set_marker(TS, True)
    _drain(monkeypatch, running=True, done=1200, total=50000)
    r = c.get(route)
    assert r.status_code == 200, r.text
    assert r.json()["rebuilding"] == {"done": 1200, "total": 50000}


@pytest.mark.parametrize("route", ROUTES)
def test_marker_without_a_drain_says_why_it_waits_with_no_figures(env, monkeypatch, route):
    """Row 567 (R886): nothing rebuilds, so the note names the reason and never says "being rebuilt"."""
    from src.analytics import bulk_build

    c, TS = env
    _set_marker(TS, True)
    _drain(monkeypatch, running=False)
    monkeypatch.setattr(bulk_build, "waiting_reason", lambda: "import")
    r = c.get(route)
    assert r.status_code == 200, r.text
    assert r.json()["rebuilding"] == {"waiting": "import"}


def test_marker_with_the_heal_running_carries_no_figures(env, monkeypatch):
    from src.analytics import bulk_build

    c, TS = env
    _set_marker(TS, True)
    monkeypatch.setattr(bulk_build, "_running_rebuilder", lambda: "heal")
    assert c.get("/api/insights/window-note").json() == {"rebuilding": {}}


def test_the_light_endpoint_answers_from_the_marker_alone(env, monkeypatch):
    c, TS = env
    _set_marker(TS, False)
    assert c.get("/api/insights/window-note").json() == {"rebuilding": None}
    _set_marker(TS, True)
    _drain(monkeypatch, running=True, done=3, total=9)
    assert c.get("/api/insights/window-note").json() == {"rebuilding": {"done": 3, "total": 9}}


def test_a_cached_answer_never_carries_a_note_from_another_time(env, monkeypatch):
    """The answer is cached; the note is read on every request, after it."""
    c, TS = env
    monkeypatch.setattr(insights_mod, "_CACHE_TTL_S", 600)
    _set_marker(TS, True)
    _drain(monkeypatch, running=True, done=1, total=2)
    first = c.get("/api/insights/associations?term=budget&min_cooccur=1").json()
    assert first["rebuilding"] == {"done": 1, "total": 2}
    _set_marker(TS, False)
    second = c.get("/api/insights/associations?term=budget&min_cooccur=1").json()
    assert "rebuilding" not in second
    assert second["pairs"] == first["pairs"]


def test_the_drain_counts_come_from_the_drain_job_itself(monkeypatch):
    import src.api.backup_v2  # noqa: F401 - registers the drain job
    from src.jobs.background import get_job

    job = get_job(window_note.DRAIN_JOB)
    assert job is not None, "the drain job's kind moved: update window_note.DRAIN_JOB"
    monkeypatch.setattr(job, "status", lambda: {"running": True, "done": 40, "total": 100})
    assert window_note._drain_counts() == {"done": 40, "total": 100}
    monkeypatch.setattr(job, "status", lambda: {"running": False, "done": 100, "total": 100})
    assert window_note._drain_counts() == {}
    monkeypatch.setattr(job, "status", lambda: {"running": True, "done": 0, "total": 0})
    assert window_note._drain_counts() == {}, "a total not known yet is no figure"


def test_an_unreadable_marker_shows_no_note():
    class Broken:
        def execute(self, *a, **k):
            raise RuntimeError("locked")

    assert window_note.rebuilding(Broken()) is None
    assert window_note.with_note(Broken(), {"a": 1, "rebuilding": {}}) == {"a": 1}


def test_the_note_takes_no_write_lock_while_the_marker_is_set(env, monkeypatch):
    """R877 (3): the endpoints read through ordinary pooled sessions and take no write lock while the marker is set."""
    from src.database import writer

    c, TS = env
    _set_marker(TS, True)
    _drain(monkeypatch, running=True, done=5, total=10)
    calls: list[str] = []
    real = writer.write_gate.acquire

    def spy(*a, **k):
        calls.append(threading.current_thread().name)
        return real(*a, **k)

    monkeypatch.setattr(writer.write_gate, "acquire", spy)
    with TS() as s:
        assert window_note.rebuilding(s) == {"done": 5, "total": 10}
        assert window_note.with_note(s, {"x": 1}) == {"x": 1, "rebuilding": {"done": 5, "total": 10}}
    assert calls == [], f"the note's read took the write gate: {calls}"


def test_a_keyword_view_answers_while_the_drains_writer_holds_the_gate(env, monkeypatch):
    """A slow read never holds the writer, and the writer never holds the read: with the gate held by another
    thread for the whole request (the drain's batch commit), the note and the views still answer."""
    from src.database import writer

    c, TS = env
    _set_marker(TS, True)
    _drain(monkeypatch, running=True, done=5, total=10)
    held, release = threading.Event(), threading.Event()

    def holder():
        with writer.write_lock():
            held.set()
            release.wait(60)

    t = threading.Thread(target=holder, name="drain-writer", daemon=True)
    t.start()
    assert held.wait(10)
    out: dict[str, object] = {}

    def ask():
        for route in ["/api/insights/window-note", *ROUTES[:5]]:
            out[route] = c.get(route).json().get("rebuilding")

    try:
        reader = threading.Thread(target=ask, daemon=True)
        reader.start()
        reader.join(60)
        assert not reader.is_alive(), "a keyword view waited on the writer's gate"
    finally:
        release.set()
        t.join(10)
    assert all(v == {"done": 5, "total": 10} for v in out.values()), out


@pytest.mark.parametrize("lang", LANGS)
def test_the_two_strings_ship_in_every_language_in_both_views(lang):
    full = json.loads((ROOT / f"src/static/locales/{lang}.json").read_text(encoding="utf-8"))
    simple = json.loads((ROOT / f"src/static/simple/locales/{lang}.json").read_text(encoding="utf-8"))["strings"]
    for d in (full, simple):
        assert d.get(K1), f"{lang}: the note is missing"
        assert "{done}" in d.get(K2, "") and "{total}" in d.get(K2, ""), f"{lang}: the progress line is missing a slot"
    if lang != "en":
        assert full[K1] != K1 and full[K2] != K2


def test_every_keyword_view_draws_the_note():
    core = (ROOT / "src/static/app-core.js").read_text(encoding="utf-8")
    assert K1 in core and K2 in core and "/api/insights/window-note" in core
    corpus = (ROOT / "src/static/app-corpus.js").read_text(encoding="utf-8")
    assert corpus.count('ooWindowNoteInto($("ins-window-note"))') >= 3  # explore, keyword map, level map
    assert 'id="ins-window-note"' in (ROOT / "src/static/index.html").read_text(encoding="utf-8")
    assert "ooWindowNoteText(" in (ROOT / "src/static/app-boot.js").read_text(encoding="utf-8")  # the hover
    reader = (ROOT / "src/static/reader.js").read_text(encoding="utf-8")
    assert K1 in reader and "d.rebuilding" in reader  # the reader's keyword hover
    simple = (ROOT / "src/static/simple/simple.js").read_text(encoding="utf-8")
    assert K1 in simple and K2 in simple and "/api/insights/window-note" in simple
