"""Rows 1107 and 1108 (lane P's stated limits on #2709, comment 7839637141).

1107: an encryption run holds an operating-system lock on ``<leftover>.held`` for its whole export, verification and swap, so
a Delete in any process refuses that leftover however long the run takes (the 10-minute window alone missed a long verification).
A sidecar a run left when it ended (a kill) is not held and does not refuse; one that cannot be locked refuses (fail closed).
1108: a ``pending`` mark left by a rewrite that never wrote (a stop between the mark and the first page) no longer makes the copy
"unrecorded" when only its change time moved; ``note_overwritten`` never raises, its import included.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
"""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap

import pytest

from tests.test_leftover_copies_row1046_1048 import _CIPHER_HEAD, _copy, _leftover, folder  # noqa: F401 - the fixture


def test_a_leftover_an_encryption_still_holds_is_refused_however_old(folder):
    from src.database import enc_leftover as el

    data, _live = folder
    p = _leftover(data, "corpus.db", _CIPHER_HEAD)  # an hour old: past the RECENT window
    with el.export_held(p):
        side = p.with_name(p.name + el.HELD_SUFFIX)
        assert side.exists()
        out = el.remove_leftover(p.name)
        assert not out["removed"] and out["message"] == el.BUSY and p.exists(), out
    assert not side.exists(), "the run's sidecar goes when the run ends"
    out = el.remove_leftover(p.name)
    assert out["removed"] and not p.exists()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX child holding the lock; Windows proven by the in-process case")
def test_a_run_in_another_process_is_seen(folder, tmp_path):
    from src.database import enc_leftover as el

    data, _live = folder
    p = _leftover(data, "corpus.db", _CIPHER_HEAD)
    ready = tmp_path / "ready"
    code = textwrap.dedent(f"""
        import sys, time
        from pathlib import Path
        from src.database.enc_leftover import export_held
        with export_held(Path({str(p)!r})):
            Path({str(ready)!r}).write_text("1")
            sys.stdin.read()
    """)
    child = subprocess.Popen([sys.executable, "-c", code], stdin=subprocess.PIPE, cwd=os.getcwd())
    try:
        for _ in range(200):
            if ready.exists():
                break
            child.poll()
            assert child.returncode is None
            import time

            time.sleep(0.05)
        out = el.remove_leftover(p.name)
        assert not out["removed"] and out["message"] == el.BUSY and p.exists(), out
    finally:
        child.communicate(b"", timeout=30)
    out = el.remove_leftover(p.name)
    assert out["removed"] and not p.exists()


def test_a_sidecar_a_killed_run_left_does_not_refuse_and_goes_with_the_leftover(folder):
    from src.database import enc_leftover as el

    data, _live = folder
    p = _leftover(data, "corpus.db", _CIPHER_HEAD)
    side = p.with_name(p.name + el.HELD_SUFFIX)
    side.write_bytes(b"")  # its existence means nothing: no lock is held on it
    out = el.remove_leftover(p.name)
    assert out["removed"] and not p.exists() and not side.exists()
    assert side.name not in {c["name"] for c in el.list_leftovers()}


def test_a_sidecar_that_cannot_be_locked_refuses(folder, monkeypatch):
    import src.safety.file_lock as fl
    from src.database import enc_leftover as el

    data, _live = folder
    p = _leftover(data, "corpus.db", _CIPHER_HEAD)
    p.with_name(p.name + el.HELD_SUFFIX).write_bytes(b"")

    def no_lock(fd, shared):
        raise OSError(38, "Function not implemented")

    monkeypatch.setattr(fl, "_try_os_lock", no_lock)
    out = el.remove_leftover(p.name)
    assert not out["removed"] and out["message"] == el.BUSY and p.exists()


def test_the_export_runs_under_the_held_sidecar(folder, monkeypatch, tmp_path):
    """The encryption's own export, verification and swap hold the sidecar (seen from inside the export step)."""
    import src.database.encrypt_tool as et
    from src.database import enc_leftover as el

    seen: list[bool] = []
    real = el.export_held

    def watch(enc_tmp):
        cm = real(enc_tmp)

        class _W:
            def __enter__(self):
                cm.__enter__()
                seen.append(enc_tmp.with_name(enc_tmp.name + el.HELD_SUFFIX).exists())

            def __exit__(self, *a):
                return cm.__exit__(*a)

        return _W()

    monkeypatch.setattr(el, "export_held", watch)

    def stop(*a, **k):
        raise et.EncryptToolError("stopped here for the test")

    monkeypatch.setattr(et, "_drain_wal", stop)
    store = tmp_path / "custody_log.db"
    import sqlite3

    con = sqlite3.connect(store)
    con.execute("CREATE TABLE t(x)")
    con.commit()
    con.close()
    with pytest.raises(et.EncryptToolError):
        et._export_and_swap(store, "k" * 64, "20261218T000000Z", False, [])
    assert seen == [True]
    assert not list(tmp_path.glob("*.held")), "the sidecar goes when the run ends, a failed one included"


def test_a_pending_mark_on_a_copy_never_rewritten_keeps_it_offered(folder):
    """Row 1108: a stop between the pending mark and the first page leaves SQLite's header and the copy's modification time;
    a later change time (a chmod) no longer makes it "unrecorded"."""
    from src.backup import own_net as own

    data, live = folder
    net = _copy(data, live)
    before = {c["name"] for c in own.list_copies()["copies"]}
    assert net.name in before
    assert own.note_overwritten(net.name, os.lstat(net), "pending", True)
    os.chmod(net, 0o600)  # the change time moves; nothing is written
    got = own.list_copies()
    assert net.name in {c["name"] for c in got["copies"]} and not got["unrecorded"], got


def test_a_pending_mark_does_not_cover_a_copy_written_since(folder):
    """Row 1108's limit, fail closed: a copy whose modification time moved after its pending mark (a write reached it) is not
    matched by the looser rule while its head is SQLite's."""
    from src.backup import own_net as own

    data, live = folder
    net = _copy(data, live)
    assert own.note_overwritten(net.name, os.lstat(net), "pending", True)
    st = os.lstat(net)
    os.utime(net, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))
    got = own.list_copies()
    assert net.name not in {c["name"] for c in got["copies"]} and got["unrecorded"] == 1, got


def test_note_overwritten_never_raises_even_on_its_import(monkeypatch):
    import builtins

    from src.backup import own_net as own

    real = builtins.__import__

    def refuse(name, *a, **k):
        if name == "src.safety.file_lock":
            raise ImportError("refused for the test")
        return real(name, *a, **k)

    monkeypatch.setattr(builtins, "__import__", refuse)
    assert own.note_overwritten("x.db", os.stat(__file__), "pending", True) is False
