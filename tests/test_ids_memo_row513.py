"""Row 513 A (R878): Explore's Overview resolves one search once, not four times, and the answer never outlives a change.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

``insights._resolve_corpus`` keeps the ids, the total and the capped mark of a search resolution in a small in-memory
memo, keyed by every argument and by a corpus generation. Pinned here: the payloads are the same with the memo on and
off; the four Overview calls resolve once; and every generation mover (a commit on another connection, a gated write,
``served_cache.invalidate`` (a swap, a VACUUM, the panic wipe), an engine dispose (the unlock), the entry's age) forces a
fresh resolution.
"""

from __future__ import annotations

import threading
import time
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import sessionmaker

import src.api.insights as insights_mod
import src.api.main as main_mod
from src.api import served_cache
from src.api.main import app
from src.api.ratelimit import limiter
from src.database.models import Article, Base, Source
from src.database.session import get_db
from tests._app_engine import app_sqlite_engine

OVERVIEW = [
    "/api/insights/corpus-keywords",
    "/api/insights/corpus-www",
    "/api/insights/corpus-sources",
    "/api/insights/corpus-sentiment",
]
VOLATILE = {"computed_at", "cached", "cache_ttl_s", "as_of", "cache_age_s", "duration_ms", "timing"}


@pytest.fixture()
def env(tmp_path, monkeypatch):
    from src.config import kv_store
    from src.database.country_form import stamp_new_store
    from src.database.fts import ensure_fts
    from src.database.fts_norm import install_pool_hook

    install_pool_hook()
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 's.db'}")
    kv_store.kv_invalidate()
    engine = app_sqlite_engine(tmp_path / "s.db", future=True, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    stamp_new_store(engine, had_tables=False)
    ensure_fts(engine)
    TS = sessionmaker(bind=engine, future=True)

    def _db():
        db = TS()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = _db
    with TS() as s:
        src = Source(name="Wire", domain="wire.test")
        s.add(src)
        s.flush()
        t0 = datetime(2026, 1, 1)
        for i in range(14):
            s.add(Article(url=f"https://w/{i}", canonical_url=f"https://w/{i}", source_id=src.id, title=f"harbour {i}",
                          content=("harbour strike " if i % 2 else "harbour calm ") * (1 + i % 3), hash=f"w{i:063d}",
                          published_at=t0 + timedelta(days=i), language="en"))
        s.commit()
        source_id = src.id
    monkeypatch.setattr(insights_mod, "_CACHE_TTL_S", 0)  # every request computes; the payload cache is not what is tested
    calls = {"n": 0}
    real = main_mod._query_articles

    def counting(*a, **k):
        calls["n"] += 1
        return real(*a, **k)

    monkeypatch.setattr(main_mod, "_query_articles", counting)
    insights_mod._ids_memo_clear()
    limiter.reset()
    with TestClient(app) as c:
        yield c, engine, TS, calls, source_id
    app.dependency_overrides.clear()
    insights_mod._ids_memo_clear()
    limiter.reset()


def _strip(payload):
    if isinstance(payload, dict):
        return {k: _strip(v) for k, v in payload.items() if k not in VOLATILE}
    if isinstance(payload, list):
        return [_strip(v) for v in payload]
    return payload


def _overview(c, query="harbour", **extra):
    out = []
    for ep in OVERVIEW:
        r = c.get(ep, params={"query": query, **extra})
        assert r.status_code == 200, (ep, r.text)
        out.append(_strip(r.json()))
    return out


def _add_article(TS, source_id, i, content="harbour strike"):
    with TS() as s:
        s.add(Article(url=f"https://n/{i}", canonical_url=f"https://n/{i}", source_id=source_id, title=f"new {i}",
                      content=content, hash=f"n{i:063d}", published_at=datetime(2026, 2, 1), language="en"))
        s.commit()


def test_the_four_overview_calls_resolve_once_and_answer_as_with_no_memo(env, monkeypatch):
    c, _engine, _TS, calls, _sid = env
    for query, extra in (("harbour", {}), ("strike", {}), ("harbour AND calm", {}), ("harbour", {"language": "en"})):
        insights_mod._ids_memo_clear()
        calls["n"] = 0
        with_memo = _overview(c, query, **extra)
        assert calls["n"] == 1, (query, calls["n"])
        monkeypatch.setenv("OO_IDS_MEMO", "0")
        calls["n"] = 0
        without = _overview(c, query, **extra)
        assert calls["n"] == len(OVERVIEW)
        monkeypatch.delenv("OO_IDS_MEMO")
        assert with_memo == without, query


def test_different_arguments_never_share_an_answer(env):
    c, *_rest, calls, _sid = env
    a = _overview(c, "strike")
    b = _overview(c, "calm")
    assert a != b
    assert calls["n"] == 2
    _overview(c, "strike", language="fr")
    assert calls["n"] == 3


def test_a_commit_on_another_connection_forces_a_recount(env):
    """An article added by a session the write gate never sees (this fixture's own): SQLite's data_version moves."""
    c, _engine, TS, calls, sid = env
    first = c.get(OVERVIEW[0], params={"query": "strike"}).json()
    _add_article(TS, sid, 1)
    calls["n"] = 0
    second = c.get(OVERVIEW[0], params={"query": "strike"}).json()
    assert calls["n"] == 1, "the memo answered across a commit"
    assert second["total_matched"] == first["total_matched"] + 1


def test_a_delete_forces_a_recount(env):
    c, _engine, TS, calls, _sid = env
    first = c.get(OVERVIEW[2], params={"query": "strike"}).json()
    with TS() as s:
        aid = s.execute(text("SELECT id FROM articles WHERE content LIKE '%strike%' LIMIT 1")).scalar_one()
        s.execute(text("DELETE FROM articles WHERE id = :a"), {"a": aid})
        s.commit()
    calls["n"] = 0
    second = c.get(OVERVIEW[2], params={"query": "strike"}).json()
    assert calls["n"] == 1
    assert second["total_matched"] == first["total_matched"] - 1


def test_a_gated_write_moves_the_generation(env, monkeypatch):
    """A write the gate counts (``grants``) moves the key even if data_version had not."""
    c, *_rest, calls, _sid = env
    grants = [100]
    monkeypatch.setattr(served_cache, "change_probe", lambda: grants[0])
    _overview(c, "strike")
    assert calls["n"] == 1
    grants[0] += 1
    _overview(c, "strike")
    assert calls["n"] == 2


@pytest.mark.parametrize("how", ["invalidate", "dispose"])
def test_a_swap_a_wipe_or_an_unlock_forgets_the_memo(env, how):
    """``served_cache.invalidate`` is what a restore's swap, a VACUUM and the panic wipe call; an engine dispose is what the
    unlock (and every swap) does. Either one empties the memo outright."""
    c, engine, *_rest, calls, _sid = env
    _overview(c, "strike")
    assert insights_mod._IDS_MEMO
    if how == "invalidate":
        served_cache.invalidate()
    else:
        engine.dispose()
    assert not insights_mod._IDS_MEMO
    calls["n"] = 0
    _overview(c, "strike")
    assert calls["n"] == 1


@pytest.mark.parametrize("which", ["data_version", "grants"])
def test_an_unreadable_mover_means_no_memo(env, monkeypatch, which):
    """``None`` from either mover is "cannot tell", never "nothing changed": every call resolves."""
    c, *_rest, calls, _sid = env
    if which == "data_version":
        monkeypatch.setattr(insights_mod, "_data_version_read", lambda _b: (None, None))
    else:
        monkeypatch.setattr(served_cache, "change_probe", lambda: None)  # the write gate off (OO_WRITE_GATE=0)
    _overview(c, "strike")
    assert calls["n"] == len(OVERVIEW)
    assert not insights_mod._IDS_MEMO


def test_an_entry_ages_out(env, monkeypatch):
    c, *_rest, calls, _sid = env
    _overview(c, "strike")
    monkeypatch.setattr(insights_mod, "_IDS_MEMO_TTL_S", -1.0)
    calls["n"] = 0
    _overview(c, "strike")
    assert calls["n"] == len(OVERVIEW)


def test_at_most_eight_entries_and_ids_only(env):
    c, *_rest, _sid = env
    for i in range(12):
        c.get(OVERVIEW[2], params={"query": "harbour", "start_date": f"2026-01-{i + 1:02d}"})
    assert 0 < len(insights_mod._IDS_MEMO) <= insights_mod._IDS_MEMO_MAX == 8
    for entry in insights_mod._IDS_MEMO.values():
        _bind, _gen, _at, ids, total, capped = entry
        assert all(isinstance(i, int) for i in ids) and isinstance(total, int) and isinstance(capped, tuple)


def test_the_capped_mark_is_the_same_on_a_hit(env, monkeypatch):
    c, *_rest, calls, _sid = env
    monkeypatch.setattr(main_mod, "_MAX_FTS_CANDIDATES", 3)
    first = [c.get(ep, params={"query": "harbour"}).json() for ep in OVERVIEW]
    assert calls["n"] == 1
    assert all(p.get("total_exact") is False and p.get("candidate_cap") == 3 for p in first), first


def test_concurrent_callers_of_one_key_share_one_resolution():
    """The four Overview GETs arrive together: the first resolves, the others wait for it and read its answer."""
    insights_mod._ids_memo_clear()

    class _Bind:
        pool = None

    class _Db:
        bind = _Bind()

        def get_bind(self):
            return self.bind

    db = _Db()
    started = threading.Event()
    runs = {"n": 0}

    def resolve():
        runs["n"] += 1
        started.set()
        time.sleep(0.2)
        return [1, 2, 3], 3, ()

    orig = insights_mod._ids_memo_generation
    insights_mod._ids_memo_generation = lambda _b: ("v", 1, 0)
    try:
        out: list = []
        threads = [threading.Thread(target=lambda: out.append(insights_mod._memoised_resolution(db, ("k",), resolve)))
                   for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(5)
    finally:
        insights_mod._ids_memo_generation = orig
        insights_mod._ids_memo_clear()
    assert runs["n"] == 1
    assert out == [([1, 2, 3], 3, ())] * 4


def test_a_clear_during_a_resolution_keeps_its_answer_out_of_the_memo():
    insights_mod._ids_memo_clear()

    class _Db:
        def get_bind(self):
            return self

    def resolve():
        insights_mod._ids_memo_clear()  # a swap lands while the search runs
        return [9], 1, ()

    orig = insights_mod._ids_memo_generation
    insights_mod._ids_memo_generation = lambda _b: ("v", 1, 0)
    try:
        assert insights_mod._memoised_resolution(_Db(), ("k2",), resolve) == ([9], 1, ())
        assert ("k2",) not in insights_mod._IDS_MEMO
    finally:
        insights_mod._ids_memo_generation = orig
        insights_mod._ids_memo_clear()


def test_a_single_connection_pool_gets_no_memo(tmp_path):
    """On a StaticPool the probe connection IS the writer, and SQLite does not move data_version for its own commits."""
    from sqlalchemy.pool import StaticPool

    engine = app_sqlite_engine(":memory:", poolclass=StaticPool, connect_args={"check_same_thread": False})
    try:
        assert insights_mod._ids_memo_generation(engine) is None
    finally:
        engine.dispose()


def test_a_quarantine_change_forces_a_recount(env):
    """Quarantining an article is a committed write: data_version moves, the next Overview resolves again and the
    quarantined article leaves the set (search excludes it by default); releasing it brings it back the same way."""
    c, _engine, TS, calls, _sid = env
    first = c.get(OVERVIEW[1], params={"query": "strike"}).json()
    with TS() as s:
        aid = s.execute(text("SELECT id FROM articles WHERE content LIKE '%strike%' ORDER BY id LIMIT 1")).scalar_one()
        s.execute(text("UPDATE articles SET quarantined = 1 WHERE id = :a"), {"a": aid})
        s.commit()
    calls["n"] = 0
    second = c.get(OVERVIEW[1], params={"query": "strike"}).json()
    assert calls["n"] == 1, "the memo answered across a quarantine change"
    assert second["total_matched"] == first["total_matched"] - 1
    with TS() as s:
        s.execute(text("UPDATE articles SET quarantined = 0 WHERE id = :a"), {"a": aid})
        s.commit()
    calls["n"] = 0
    third = c.get(OVERVIEW[1], params={"query": "strike"}).json()
    assert calls["n"] == 1 and third["total_matched"] == first["total_matched"]


def test_a_restore_and_the_panic_wipe_reach_the_clear_through_served_cache():
    """A restore's merge and the panic wipe call ``served_cache.invalidate`` (pinned in their source, the immutable
    place), and that call clears the memo through the hook this module registers at import."""
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    assert "invalidate_served_counts()" in (root / "src/backup/merge.py").read_text(encoding="utf-8")
    assert "served_cache.invalidate()" in (root / "src/safety/panic.py").read_text(encoding="utf-8")
    assert insights_mod._ids_memo_clear in served_cache._INVALIDATE_HOOKS
    insights_mod._IDS_MEMO[("planted",)] = (object(), ("v", 0, 0), 0.0, (1,), 1, ())
    served_cache.invalidate()
    assert not insights_mod._IDS_MEMO


def test_the_apps_dispose_clears_the_memo_and_every_lock_transition_disposes():
    """There is no lock of a running app: the store is locked until the passphrase opens it and stays open until the
    process ends, and the memo lives in that process's memory only. Every transition that reopens the store
    (the unlock, the encrypt-in-place, a repair or restore swap) goes through ``session.dispose_engine``, whose
    ``Engine.dispose`` runs the dispose hooks: pinned here on the real function and in the unlock's source."""
    from pathlib import Path

    from src.database import session as app_session

    root = Path(__file__).resolve().parents[1]
    unlock_src = (root / "src/api/unlock.py").read_text(encoding="utf-8")
    assert unlock_src.count("dispose_engine()") >= 3
    insights_mod._IDS_MEMO[("planted",)] = (object(), ("v", 0, 0), 0.0, (1,), 1, ())
    app_session.dispose_engine()
    assert not insights_mod._IDS_MEMO


def test_a_ring_reload_forces_a_recount(env):
    """The concept rings that widen a query are files: a Wikidata ring load or a ring-file restore replaces them through
    ``invalidate_ring_caches`` with no commit, and the next Overview must expand again."""
    from src.analytics import equivalence

    c, *_rest, calls, _sid = env
    _overview(c, "strike")
    assert calls["n"] == 1
    equivalence.invalidate_ring_caches()
    calls["n"] = 0
    _overview(c, "strike")
    assert calls["n"] == 1, "the memo answered across a ring reload"


def test_a_rebuilt_probe_connection_forces_a_recount(env):
    """``data_version`` restarts at 1 on a new connection, so a probe rebuilt after an error could read the very number an
    entry was stored under: the probe's identity is in the generation."""
    c, engine, *_rest, calls, _sid = env
    _overview(c, "strike")
    assert calls["n"] == 1
    with insights_mod._PROBE_LOCK:
        old = insights_mod._PROBE_CONNS.pop(id(engine))
    old.close()
    calls["n"] = 0
    _overview(c, "strike")
    assert calls["n"] == 1, "the memo answered through a rebuilt probe"


def test_the_version_and_the_probe_it_was_read_on_come_from_one_read(env, monkeypatch):
    """Another thread can rebuild the probe between reading the number and naming the connection: the generation must
    name the connection that READ the number, never whatever ``_PROBE_CONNS`` holds a moment later."""
    _c, engine, *_rest = env
    reader = object()
    assert insights_mod._data_version(engine) is not None  # a real probe now sits in the registry
    monkeypatch.setattr(insights_mod, "_data_version_read", lambda _b: ("5", reader))
    gen = insights_mod._ids_memo_generation(engine)
    assert gen is not None and gen[0] == "5"
    assert gen[3] == insights_mod._Same(reader)
