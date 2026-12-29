"""``POST /api/safety/secure-erase`` follows a panic wipe in this process, and runs one at a time (audit A-011).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

The route carried only ``confirm: true`` in the body, which the page itself supplies, so a request with no
panic behind it filled the live corpus volume to the brim for nothing. The gate is at the route, not in
``full_secure_erase``, so that function (and the uninstall flow that calls it directly) is untouched.
"""

from __future__ import annotations

import threading

import pytest

from tests._app_engine import app_sqlite_engine
from tests.os_scope import scope_os


@pytest.fixture()
def api(monkeypatch, tmp_path):
    monkeypatch.setenv("OO_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("OO_NO_SCHEDULER", "1")
    from fastapi.testclient import TestClient

    from src.api import safety
    from src.api.main import app

    safety._PANIC_DONE.clear()
    with TestClient(app, base_url=_HERE) as client:
        yield client, safety
    safety._PANIC_DONE.clear()


_HERE = "http://127.0.0.1:8000"


def _wipe_headers(client) -> dict:
    """Row 1034 (R1032): the panic is accepted only from the app's own page: its Origin and the per-start token."""
    return {"Origin": _HERE, "X-OO-Action-Token": client.get("/api/legal/action-token").json()["token"]}


def _spy(monkeypatch, seen: list):
    import src.safety.crypto_erase as crypto_erase

    def fake(passes=1, **_kw):
        seen.append(passes)
        return {"phase": "free-space-scrub", "passes": passes, "bytes_written": 0, "limit": "x"}

    monkeypatch.setattr(crypto_erase, "full_secure_erase", fake)


def test_a_request_with_no_panic_behind_it_is_refused_and_overwrites_nothing(api, monkeypatch):
    client, _ = api
    seen: list = []
    _spy(monkeypatch, seen)
    r = client.post("/api/safety/secure-erase", headers=_wipe_headers(client), json={"confirm": True, "passes": 8})
    assert r.status_code == 400
    assert "panic" in r.json()["detail"]
    assert seen == [], "the overwrite ran with no panic wipe behind it"


def test_confirm_is_still_required(api, monkeypatch):
    client, safety = api
    safety._PANIC_DONE.set()
    seen: list = []
    _spy(monkeypatch, seen)
    assert client.post("/api/safety/secure-erase", headers=_wipe_headers(client), json={"confirm": False}).status_code == 400
    assert seen == []


def test_after_a_panic_in_this_process_the_overwrite_runs(api, monkeypatch):
    client, safety = api
    monkeypatch.setattr("src.safety.panic_wipe", lambda **_kw: {"files_seen": 0, "files_wiped": 0})
    seen: list = []
    _spy(monkeypatch, seen)
    assert client.post("/api/safety/panic", headers=_wipe_headers(client), json={"confirm": True}).status_code == 200
    assert safety._PANIC_DONE.is_set()
    r = client.post("/api/safety/secure-erase", headers=_wipe_headers(client), json={"confirm": True, "passes": 3})
    assert r.status_code == 200 and seen == [3]


def test_a_refused_panic_does_not_open_the_gate(api):
    client, safety = api
    assert client.post("/api/safety/panic", headers=_wipe_headers(client), json={"confirm": False}).status_code == 400
    assert not safety._PANIC_DONE.is_set()


def test_a_second_overwrite_while_one_runs_is_refused(api, monkeypatch):
    client, safety = api
    safety._PANIC_DONE.set()
    import src.safety.crypto_erase as crypto_erase

    started, release = threading.Event(), threading.Event()

    def slow(passes=1, **_kw):
        started.set()
        assert release.wait(10)
        return {"phase": "free-space-scrub", "passes": passes, "bytes_written": 0, "limit": "x"}

    monkeypatch.setattr(crypto_erase, "full_secure_erase", slow)
    first: dict = {}
    t = threading.Thread(target=lambda: first.update(r=client.post("/api/safety/secure-erase", headers=_wipe_headers(client), json={"confirm": True, "passes": 1})))
    t.start()
    try:
        assert started.wait(10)
        r = client.post("/api/safety/secure-erase", headers=_wipe_headers(client), json={"confirm": True, "passes": 1})
        assert r.status_code == 409
    finally:
        release.set()
        t.join(10)
    assert first["r"].status_code == 200
    # the lock is released: a third run goes through
    release.set()
    assert client.post("/api/safety/secure-erase", headers=_wipe_headers(client), json={"confirm": True, "passes": 1}).status_code == 200


def test_a_bad_pass_count_still_answers_400_and_releases_the_lock(api):
    client, safety = api
    safety._PANIC_DONE.set()
    assert client.post("/api/safety/secure-erase", headers=_wipe_headers(client), json={"confirm": True, "passes": 2}).status_code == 400
    assert safety._ERASE_LOCK.acquire(blocking=False), "the lock was left held by a refused request"
    safety._ERASE_LOCK.release()


def test_the_overwrite_is_accepted_only_from_the_apps_own_page(api, monkeypatch):
    """Row 1627 (R1242): this server's Origin AND the per-start token, as the wipe itself."""
    client, safety = api
    safety._PANIC_DONE.set()
    seen: list = []
    _spy(monkeypatch, seen)
    good = _wipe_headers(client)
    client.headers.pop("X-OO-Action-Token", None)  # tests/conftest.py gives every test client the token
    for headers in ({}, {"Origin": _HERE}, {"X-OO-Action-Token": good["X-OO-Action-Token"]}, {**good, "Origin": "http://evil.example"},
                    {**good, "X-OO-Action-Token": "x"}):
        assert client.post("/api/safety/secure-erase", headers=headers, json={"confirm": True, "passes": 1}).status_code == 403, headers
    assert seen == []
    assert client.post("/api/safety/secure-erase", headers=good, json={"confirm": True, "passes": 1}).status_code == 200


@pytest.mark.parametrize("state", ["locked", "fresh"])
def test_the_overwrite_answers_after_the_wipe_left_the_app_locked(api, monkeypatch, state):
    """Row 1627: the wipe of an encrypted library leaves the process without a key; every request then met the lock gate's 503."""
    from src.api import unlock

    client, safety = api
    headers = _wipe_headers(client)
    seen: list = []
    _spy(monkeypatch, seen)
    monkeypatch.setattr(unlock, "app_lock_state", lambda *a, **k: state)
    # the gate is really closed: an ordinary route answers 503
    assert client.get("/api/safety/settings").status_code == 503
    assert client.post("/api/safety/secure-erase", headers=headers, json={"confirm": True, "passes": 3}).status_code == 400
    assert seen == []  # reachable, and still refused with no panic wipe behind it
    safety._PANIC_DONE.set()
    assert client.post("/api/safety/secure-erase", headers=headers, json={"confirm": True, "passes": 3}).status_code == 200
    assert seen == [3]


def test_the_overwrite_waits_until_the_wipe_has_let_go(monkeypatch, tmp_path):
    from src.safety import crypto_erase as ce

    held = [2]
    slept: list = []
    synced: list = []

    def sleep(s):
        slept.append(s)
        if len(slept) == 3:
            held[0] = 0

    monkeypatch.setattr(ce, "held_count", lambda: held[0])
    monkeypatch.setattr(ce.time, "sleep", sleep)
    monkeypatch.setattr(ce, "_sync_disks", lambda: synced.append(len(slept)))
    assert ce._wait_for_held(tmp_path) == 0
    assert len(slept) == 3 and synced == [3], "the file system writes out what it freed after the last descriptor is let go"


def test_the_overwrite_waits_while_the_late_pass_writes_its_last_bytes(monkeypatch, tmp_path):
    """The late pass takes its files off the list first and then writes and closes them, holding this lock."""
    import threading

    from src.safety import crypto_erase as ce

    monkeypatch.setattr(ce, "_sync_disks", lambda: None)
    done = threading.Event()
    with ce._HELD_LOCK:
        waiter = threading.Thread(target=lambda: (ce._wait_for_held(tmp_path), done.set()))
        waiter.start()
        assert not done.wait(1.0), "it went on while the late pass still held the lock"
    waiter.join(20)
    assert done.is_set()


def test_the_overwrite_says_how_many_files_it_did_not_wait_out(monkeypatch, tmp_path):
    from src.safety import crypto_erase as ce

    monkeypatch.setattr(ce, "_HELD_WAIT_S", 0.0)
    monkeypatch.setattr(ce, "held_count", lambda: 2)
    assert ce._wait_for_held(tmp_path) == 2


def test_the_wait_is_longer_than_the_wipes_late_pass():
    from src.safety import crypto_erase as ce
    from src.safety import panic

    assert ce._HELD_WAIT_S >= panic._LATE_RESCRUB_S * 2


@pytest.mark.skipif(not __import__("os").path.isdir("/proc/self/fd"), reason="only Linux tells which deleted files are open")
def test_a_library_file_a_request_still_has_open_is_waited_for(monkeypatch, tmp_path):
    """The app's own connection, in use when the pool was closed, keeps every block of the deleted library until it ends."""
    import sqlite3

    from src.safety import crypto_erase as ce

    con = sqlite3.connect(tmp_path / "open_omniscience.db")
    con.execute("CREATE TABLE a (x)")
    (tmp_path / "open_omniscience.db").unlink()
    with (tmp_path / "app.lock").open("w") as other:
        (tmp_path / "app.lock").unlink()
        assert ce._still_open(tmp_path) == 1, "the library's file, not another deleted file"
        monkeypatch.setattr(ce, "_HELD_STEP_S", 0.0)
        monkeypatch.setattr(ce.time, "sleep", lambda _s: con.close())
        assert ce._wait_for_held(tmp_path) == 0
        assert not other.closed


def test_the_late_pass_rewrites_before_and_after_it_closes_what_a_request_gave_back(monkeypatch):
    """Row 1627, met in a real browser: one request was using a connection when the wipe closed the pool; it went back to the replaced
    pool, which kept the deleted library open for as long as the app ran."""
    from src.safety import crypto_erase as ce
    from src.safety import panic

    order: list = []
    monkeypatch.setattr("src.database.session.close_returned_connections", lambda: order.append("close"))
    monkeypatch.setattr(ce, "rescrub_held", lambda **k: order.append(("rewrite", k["close"])))
    monkeypatch.setattr(ce, "retry_names_left", lambda *a, **k: order.append("names"))
    panic._late_pass(3)
    assert order == [("rewrite", False), "close", ("rewrite", True), "names"], "rewritten once even if the close hangs, and again after it"


@pytest.mark.parametrize("dev, closes", [("same", True), ("other", False), (None, False)])
def test_nothing_is_closed_by_path_while_another_drive_may_be_at_the_folders_place(monkeypatch, tmp_path, dev, closes):
    """Closing SQLite's last connection deletes ``<db>-wal`` by path: with another drive there, that drive's own file."""
    from src import paths
    from src.safety import panic

    here = tmp_path.stat().st_dev
    monkeypatch.setattr(paths, "data_dir_path", lambda: tmp_path / "gone")
    monkeypatch.setattr(paths, "erased_folder_of", lambda _p: True)
    monkeypatch.setattr(paths, "erased_device", lambda _p: {"same": here, "other": here + 1, None: None}[dev])
    closed: list = []
    monkeypatch.setattr("src.database.session.close_returned_connections", lambda: closed.append(1))
    panic.close_returned()
    assert bool(closed) is closes


def test_the_apps_own_connections_are_let_go_where_nothing_tells_that_they_are_open(monkeypatch, tmp_path):
    """macOS has no ``/proc``: the close is made at least once, whatever the count says."""
    from src.safety import crypto_erase as ce

    done: list = []
    monkeypatch.setattr(ce, "_still_open", lambda _b: 0)
    monkeypatch.setattr(ce, "held_count", lambda: 0)
    monkeypatch.setattr("src.safety.panic.close_returned", lambda: done.append("returned"))
    monkeypatch.setattr("src.database.connect.let_go_of_idle_readers", lambda: done.append("readers"))
    assert ce._wait_for_held(tmp_path) == 0
    assert done == ["returned", "readers"]


@pytest.fixture()
def erased(monkeypatch, tmp_path):
    """A data folder an erase removed, on this drive."""
    from src import paths

    base = tmp_path / "gone"
    monkeypatch.setattr(paths, "erased_folder_of", lambda _p: True)
    monkeypatch.setattr(paths, "erased_device", lambda _p: tmp_path.stat().st_dev)
    return base


def test_the_folder_is_looked_at_after_the_wait(monkeypatch, erased):
    from src.safety import crypto_erase as ce

    seen: list = []
    monkeypatch.setattr(ce, "_wait_for_held", lambda _b: seen.append("wait") or 0)
    real = ce._is_real_dir
    monkeypatch.setattr(ce, "_is_real_dir", lambda p: seen.append("look") or real(p))
    out = ce.full_secure_erase(1, base_dir=erased, _cap_bytes=4096)
    assert seen[:2] == ["wait", "look"] and out["scrub_not_done"] is None and out["bytes_written"] == 4096


def test_a_scrub_folder_that_lands_on_another_drive_is_never_filled(monkeypatch, erased, tmp_path):
    import os
    from types import SimpleNamespace

    from src.safety import crypto_erase as ce

    real = os.stat

    def stat(p, *a, **k):
        st = real(p, *a, **k)
        return SimpleNamespace(st_dev=st.st_dev + 1) if ce._SCRUB_PREFIX in os.path.basename(os.fspath(p)) else st

    monkeypatch.setattr(ce, "_wait_for_held", lambda _b: 0)
    monkeypatch.setattr(ce, "_fill_free_space", lambda *_a: pytest.fail("the fill ran on another drive"))
    scope_os(monkeypatch, ce, stat=stat)
    out = ce.full_secure_erase(3, base_dir=erased, _cap_bytes=4096)
    assert out["scrub_not_done"] == "other_drive" and out["bytes_written"] == 0 and out["scrub_location"] == "none"
    assert not [p for p in tmp_path.iterdir() if p.name.startswith(ce._SCRUB_PREFIX)]


def test_only_the_passes_that_wrote_are_reported(monkeypatch, erased):
    from src.safety import crypto_erase as ce

    wrote = iter((4096, 4096, 0))
    monkeypatch.setattr(ce, "_wait_for_held", lambda _b: 0)
    monkeypatch.setattr(ce, "_fill_free_space", lambda *_a: next(wrote))
    assert ce.full_secure_erase(3, base_dir=erased)["passes"] == 2


def test_a_connection_given_back_after_the_disposal_is_really_closed(monkeypatch, tmp_path):
    import weakref

    from sqlalchemy.pool import QueuePool

    from src.database import session

    engine = app_sqlite_engine(tmp_path / "open_omniscience.db", poolclass=QueuePool)
    in_use = engine.connect()
    in_use.exec_driver_sql("CREATE TABLE a (x)")
    raw = in_use.connection.dbapi_connection
    replaced = engine.pool
    monkeypatch.setattr(session, "_REPLACED_POOLS", weakref.WeakSet([replaced]))
    engine.dispose()
    in_use.close()  # the request ends: its connection goes back to the replaced pool, open
    raw.execute("SELECT 1")
    session.close_returned_connections()
    with pytest.raises(Exception, match="closed"):
        raw.execute("SELECT 1")


@pytest.mark.skipif(not __import__("os").path.isdir("/proc/self/fd"), reason="only Linux tells which deleted files are open")
def test_the_descriptor_the_apps_own_readers_keep_is_let_go(monkeypatch, tmp_path):
    """R789 keeps one descriptor on the library for the life of the app; after a wipe it kept the whole deleted library on the disk."""
    import sqlite3

    from src.database import store_pins
    from src.database.connect import store_reader
    from src.safety import crypto_erase as ce

    db = tmp_path / "open_omniscience.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE a (x)")
    con.close()
    monkeypatch.setattr(store_pins, "PINNED", {str(db.resolve())})
    with store_reader(db):
        pass
    db.unlink()
    assert ce._still_open(tmp_path) == 1, "kept for the library, as R789 says"
    monkeypatch.setattr(ce, "_HELD_STEP_S", 0.0)
    monkeypatch.setattr(ce, "_HELD_WAIT_S", 5.0)
    assert ce._wait_for_held(tmp_path) == 0


def test_a_library_kept_on_another_drive_is_said_and_never_called_overwritten(monkeypatch, erased, tmp_path):
    from src import paths
    from src.safety import crypto_erase as ce

    elsewhere = tmp_path / "other" / "mine.sqlite"
    elsewhere.parent.mkdir()
    elsewhere.write_bytes(b"x")
    monkeypatch.setattr(paths, "data_dir_path", lambda: erased)
    monkeypatch.setattr(ce, "_LIBRARY_PLACE", None)
    monkeypatch.setattr(ce, "_LAST_ERASE_ENCRYPTED", True)
    monkeypatch.setattr(ce, "_LAST_ERASE_SEPARATE", False)
    monkeypatch.setattr(ce, "_wait_for_held", lambda _b: 0)
    ce._note_library_place(elsewhere)
    same = ce.full_secure_erase(1, _cap_bytes=4096)
    assert same["library_elsewhere"] is False and same["limit"] == ce._SCRUB_NOTE
    monkeypatch.setattr(ce, "_LIBRARY_PLACE", (str(elsewhere), tmp_path.stat().st_dev + 1))
    other = ce.full_secure_erase(1, _cap_bytes=4096)
    assert other["library_elsewhere"] is True and other["limit"] == "", "nothing is claimed of a drive it did not write on"
    if __import__("os").path.isdir("/proc/self/fd"):
        with elsewhere.open("rb"):
            elsewhere.unlink()
            assert ce._still_open(erased) == 1, "a library outside the data folder is waited for too"
    elsewhere.unlink(missing_ok=True)  # where there is no /proc it is still there
    ce._note_library_place(elsewhere)
    assert ce._LIBRARY_PLACE[1] == tmp_path.stat().st_dev + 1, "a second wipe, which finds no file, keeps the first one's answer"


def test_a_page_whose_request_was_cut_off_can_ask_how_it_ended(api, monkeypatch):
    client, safety = api
    seen: list = []
    _spy(monkeypatch, seen)
    monkeypatch.setattr(safety, "_LAST_OVERWRITE", None)
    monkeypatch.setattr(safety, "_OVERWRITES", 0)
    safety._PANIC_DONE.set()
    headers = _wipe_headers(client)

    def ask(h=headers):
        return client.post("/api/safety/secure-erase", headers=h, json={"confirm": True, "result": True})

    assert ask().json() == {"running": False, "run": 0, "result": None} and seen == []
    done = client.post("/api/safety/secure-erase", headers=headers, json={"confirm": True, "passes": 3}).json()
    assert ask().json() == {"running": False, "run": 1, "result": done} and seen == [3], "asking starts nothing"
    with safety._ERASE_LOCK:
        assert ask().json()["running"] is True
    assert ask({"Origin": "http://evil.example"}).status_code == 403


def test_the_power_button_works_after_a_wipe_and_not_on_a_locked_app(api, monkeypatch):
    client, safety = api
    monkeypatch.setattr("src.api.unlock.app_lock_state", lambda: "locked")
    asked: list = []
    monkeypatch.setattr("src.safety.shutdown.request_shutdown", lambda confirm: asked.append(confirm) or {"ok": True})
    assert client.post("/api/system/shutdown", json={"confirm": True}).status_code == 503 and asked == []
    safety._PANIC_DONE.set()
    with safety._ERASE_LOCK:
        assert client.post("/api/system/shutdown", json={"confirm": True}).status_code == 409 and asked == [], "an overwrite is running"
        gone = client.post("/api/safety/uninstall", headers=_wipe_headers(client), json={"confirm": True})
        assert gone.status_code == 409 and "still being overwritten" in gone.json()["detail"], "the uninstall stops the app too"
        monkeypatch.setattr("src.api.legal.perform_decline_uninstall", lambda: pytest.fail("the decline ran beside an overwrite"))
        gone = client.post("/api/legal/decline", headers=_wipe_headers(client), json={"confirm": True, "word": "UNINSTALL"})
        assert gone.status_code == 409 and "still being overwritten" in gone.json()["detail"], "declining the legal documents stops it too"
    safety._PANIC_DONE.clear()
    safety._PANIC_RUNNING.set()
    try:
        refused = client.post("/api/system/shutdown", json={"confirm": True})
        assert refused.status_code == 409 and asked == [], "a wipe is running"
        assert "erasing data or overwriting free disk space" in refused.json()["detail"], "the wipe may already be past its erase"
    finally:
        safety._PANIC_RUNNING.clear()
    safety._PANIC_DONE.set()
    assert client.post("/api/system/shutdown", json={"confirm": True}).status_code == 200 and asked == [True]
    assert client.get("/api/articles").status_code == 503
