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

from tests import test_leftover_copies_row1046_1048 as _base
from tests.test_leftover_copies_row1046_1048 import _CIPHER_HEAD, _copy, _leftover

folder = _base.folder  # the same fixture, shared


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
    assert not out["removed"] and out["message"] == el.NOT_IDENTIFIED and p.exists(), "never said as a running encryption"


@pytest.mark.parametrize("planted", ["folder", "second_name"])
def test_a_sidecar_that_is_not_a_plain_file_of_its_own_refuses(folder, planted):
    """Security read A of 17a73739a: a folder (or a file with a second name) at the sidecar's name never reads as "free"."""
    from src.database import enc_leftover as el

    data, _live = folder
    p = _leftover(data, "corpus.db", _CIPHER_HEAD)
    side = p.with_name(p.name + el.HELD_SUFFIX)
    if planted == "folder":
        side.mkdir()
    else:
        side.write_bytes(b"")
        os.link(side, data / "another-name")
    out = el.remove_leftover(p.name)
    assert not out["removed"] and out["message"] == el.NOT_IDENTIFIED and p.exists()


@pytest.mark.parametrize("planted", ["folder", "file"])
def test_a_run_whose_sidecar_cannot_be_made_does_not_start(folder, tmp_path, planted):
    """Security read B of 17a73739a: no sidecar would leave the copy to the time window alone, so the run stops before any
    export, in the tool's fixed words (no path)."""
    import sqlite3

    import src.database.encrypt_tool as et
    from src.database import enc_leftover as el

    store = tmp_path / "custody_log.db"
    con = sqlite3.connect(store)
    con.execute("CREATE TABLE t(x)")
    con.commit()
    con.close()
    ts = "20261218T000000Z"
    taken = tmp_path / f"custody_log.db.enc-{ts}{el.HELD_SUFFIX}"
    if planted == "folder":
        taken.mkdir()  # the name is taken: the sidecar cannot be made
    else:
        taken.write_bytes(b"")  # a plain file at the name is never adopted as the run's sidecar
    with pytest.raises(et.EncryptToolError) as got:
        et._export_and_swap(store, "k" * 64, ts, False, [])
    assert "could not be copied for encryption" in str(got.value) and str(tmp_path) not in str(got.value)
    assert not (tmp_path / f"custody_log.db.enc-{ts}").exists(), "nothing was exported"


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


def test_a_pending_mark_whose_handle_times_differ_still_keeps_the_copy(folder, monkeypatch):
    """Opus read A of 17a73739a: the mark is written from a handle, whose times Windows can report differently from a stat by
    name (row 591); the record's own modification time is the witness, so the copy stays offered."""
    from src.backup import own_net as own

    data, live = folder
    net = _copy(data, live)
    st = os.lstat(net)
    fake = os.stat_result((st.st_mode, st.st_ino, st.st_dev, st.st_nlink, st.st_uid, st.st_gid, st.st_size,
                           int(st.st_atime), int(st.st_mtime) + 7, int(st.st_ctime)))
    assert fake.st_mtime_ns != st.st_mtime_ns
    assert own.note_overwritten(net.name, fake, "pending", True)
    os.chmod(net, 0o600)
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


def test_the_erase_takes_a_run_sidecar_beside_a_store_outside_the_data_folder(tmp_path):
    """Opus read B of 17a73739a: the whole-data erase's pattern for a store elsewhere also takes ``<store>.enc-<time>.held``."""
    from src.safety import crypto_erase as ce

    db = tmp_path / "corpus.db"
    pats = ce._copy_patterns(tmp_path, tmp_path / "data", [db])
    assert any(p.fullmatch("corpus.db.enc-20261218T000000Z.held") for p in pats)
    assert any(p.fullmatch("corpus.db.enc-20261218T000000Z") for p in pats)
    assert not any(p.fullmatch("corpus.db.enc-20261218T000000Z.other") for p in pats)


@pytest.mark.parametrize("which", ["note_overwritten", "drop_overwritten"])
def test_note_overwritten_never_raises_even_on_its_import(monkeypatch, which):
    import builtins

    from src.backup import own_net as own

    real = builtins.__import__

    def refuse(name, *a, **k):
        if name == "src.safety.file_lock":
            raise ImportError("refused for the test")
        return real(name, *a, **k)

    monkeypatch.setattr(builtins, "__import__", refuse)
    if which == "note_overwritten":
        assert own.note_overwritten("x.db", os.stat(__file__), "pending", True) is False
    else:
        assert own.drop_overwritten("x.db") is None


def test_a_run_whose_lock_stays_contended_does_not_start_unheld(tmp_path, monkeypatch):
    """Reads of ff0b9a5f5: a Delete's look holding the new sidecar for longer than the run's short retries makes the run
    refuse, never go on unheld."""
    import errno

    import src.safety.file_lock as fl
    from src.database import enc_leftover as el

    def busy(fd, shared):
        raise BlockingIOError(errno.EWOULDBLOCK, "held")

    monkeypatch.setattr(fl, "_try_os_lock", busy)
    enc = tmp_path / "corpus.db.enc-20261218T000000Z"
    with pytest.raises(OSError), el.export_held(enc):
        pytest.fail("the run must not start")
    assert not enc.with_name(enc.name + el.HELD_SUFFIX).exists()
