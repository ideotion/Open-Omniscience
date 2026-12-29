"""Row 468: a bulk re-index never registers a listener on a pool another thread is using.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

The re-index page cache used to attach its checkout/checkin listeners to an engine the first time a re-index ran on it. SQLAlchemy
iterates a pool's listeners (a deque) with no lock, so a thread that was inside a checkout at that moment failed with "deque mutated
during iteration": CI met it once in test_batched_reindex_under_concurrent_ingest_loses_nothing, an inserter's write lost to a
listener it never asked for. The listeners now sit on the Pool class from import time. Pinned:

1. the race itself, made deterministic: a thread held inside a checkout while the first re-index block opens on the same engine;
2. the block adds no listener to the engine, and the app's session module brings the class-level pair in before its engine exists;
3. the cache still grows for an engine built after import, and a thread inside a block leaves another engine's connections alone.
"""

from __future__ import annotations

import threading

import pytest
from sqlalchemy import event, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import Pool, QueuePool

from src.analytics import reindex_cache as rc
from tests._app_engine import app_sqlite_engine

pytestmark = pytest.mark.usefixtures("no_cgroup_limit")

# Above every tier's own default (64 MiB on the large tier): a size the connection already has is never applied, and a test asking
# for it would pass without anything being grown.
_MB = 512


@pytest.fixture(autouse=True)
def _own_records_only(monkeypatch):
    """The record of grown connections belongs to the process: another test's session left open would be counted here."""
    monkeypatch.setattr(rc._HOOKS, "saved", {})


def _engine(tmp_path, name: str):
    return app_sqlite_engine(f"{tmp_path}/{name}.db", poolclass=QueuePool, pool_size=2, connect_args={"check_same_thread": False})


def test_a_thread_inside_a_checkout_survives_the_first_reindex_block(tmp_path):
    eng = _engine(tmp_path, "live")
    inside, release = threading.Event(), threading.Event()

    def _hold(*_a) -> None:
        if threading.current_thread().name == "row468-writer":
            inside.set()
            release.wait(10)

    event.listen(eng, "checkout", _hold)  # registered before any thread uses the engine, as the app's own listeners are
    errors: list[BaseException] = []

    def _writer() -> None:
        try:
            with eng.connect() as c:
                c.execute(text("SELECT 1"))
        except BaseException as exc:  # noqa: BLE001 - captured for the assertion
            errors.append(exc)

    t = threading.Thread(target=_writer, name="row468-writer")
    t.start()
    assert inside.wait(10), "the writer never reached its checkout"
    s = sessionmaker(bind=eng, future=True)()
    assert int(s.execute(text("PRAGMA cache_size")).scalar()) > -_MB * 1024, "the connection must start smaller, or nothing is grown"
    s.rollback()
    try:
        with rc.bulk_page_cache(s, _MB) as applied:  # the first re-index on this engine opens while the writer is mid-checkout
            assert applied == _MB
            assert int(s.execute(text("PRAGMA cache_size")).scalar()) == -_MB * 1024
    finally:
        release.set()
        t.join(10)
        s.close()
        eng.dispose()
    assert not errors, errors


def test_the_block_registers_nothing_on_the_engine(tmp_path):
    eng = _engine(tmp_path, "quiet")
    s = sessionmaker(bind=eng, future=True)()
    try:
        before = {ev: len(getattr(eng.pool.dispatch, ev)) for ev in ("checkout", "checkin")}
        with rc.bulk_page_cache(s, _MB):
            s.execute(text("SELECT 1"))
            s.commit()
        assert {ev: len(getattr(eng.pool.dispatch, ev)) for ev in ("checkout", "checkin")} == before
    finally:
        s.close()
        eng.dispose()


def test_the_session_module_imports_the_hooks_before_it_builds_an_engine():
    """The class-level registration is race-free only while no pool is live: the import must precede every engine in session.py."""
    from pathlib import Path

    src = (Path(__file__).resolve().parents[1] / "src" / "database" / "session.py").read_text(encoding="utf-8")
    imp = src.index("from src.analytics import reindex_cache as _reindex_cache")
    assert imp < src.index("create_engine("), "the hooks must be on the Pool class before session.py builds its first engine"


def test_a_detached_grown_connection_is_put_back_and_forgotten(tmp_path):
    eng = _engine(tmp_path, "detach")
    s = sessionmaker(bind=eng, future=True)()
    try:
        before = int(s.execute(text("PRAGMA cache_size")).scalar())
        s.rollback()
        with rc.bulk_page_cache(s, _MB):
            conn = eng.connect()
            assert int(conn.exec_driver_sql("PRAGMA cache_size").scalar()) == -_MB * 1024
            conn.detach()
            assert int(conn.exec_driver_sql("PRAGMA cache_size").scalar()) == before, "a detached connection leaves as it came"
            conn.close()
        assert not rc._HOOKS.saved
    finally:
        s.close()
        eng.dispose()


def test_the_app_session_module_brings_the_class_level_pair_in():
    import src.database.session as app_session

    assert app_session._reindex_cache is rc
    assert event.contains(Pool, "checkout", rc._on_checkout)
    assert event.contains(Pool, "checkin", rc._on_checkin)


def test_building_the_hooks_again_registers_no_second_pair(tmp_path):
    rc._PoolHooks()
    eng = _engine(tmp_path, "once")
    try:
        assert list(eng.pool.dispatch.checkout).count(rc._on_checkout) == 1
        assert list(eng.pool.dispatch.checkin).count(rc._on_checkin) == 1
        assert list(eng.pool.dispatch.detach).count(rc._on_checkin) == 1
    finally:
        eng.dispose()


def test_a_block_on_one_engine_leaves_another_engines_connections_alone(tmp_path):
    a, b = _engine(tmp_path, "a"), _engine(tmp_path, "b")
    sa, sb = sessionmaker(bind=a, future=True)(), sessionmaker(bind=b, future=True)()
    try:
        b_before = int(sb.execute(text("PRAGMA cache_size")).scalar())
        sb.rollback()
        with rc.bulk_page_cache(sa, _MB):
            assert int(sa.execute(text("PRAGMA cache_size")).scalar()) == -_MB * 1024
            assert int(sb.execute(text("PRAGMA cache_size")).scalar()) == b_before, "the same thread, the other engine: untouched"
        sa.rollback()
        sb.rollback()
        assert not rc._HOOKS.growers and not rc._HOOKS.saved, "nothing is left behind once both connections are back"
    finally:
        sa.close()
        sb.close()
        a.dispose()
        b.dispose()
