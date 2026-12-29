"""Row 1505: a store whose name is a link is encrypted where its file really is, and no plaintext stays at the link's target.

Before, the encryption moved its encrypted copy onto the link itself: the link became an ordinary encrypted file and the whole
unencrypted database stayed, unnamed, where the link had led."""

from __future__ import annotations

import os
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

pytest.importorskip("sqlcipher3")

from src import sqlite_opens  # noqa: E402
from src.database import (  # noqa: E402
    at_rest_state,
    damage,
    enc_leftover,
    encrypt_tool,
    file_identity,
    rebuild,
    repair,
)
from tests.os_scope import scope_os  # noqa: E402

KEY = "correct horse battery"
WORD = b"READABLEWORD"
MAKE = (
    "import sqlite3,sys;c=sqlite3.connect(sys.argv[1]);c.execute('pragma journal_mode='+sys.argv[2]);"
    "c.execute('create table a(t text)');c.execute(\"insert into a values('READABLEWORD')\");c.commit();c.close()"
)


@pytest.fixture(autouse=True)
def _fresh_ledger(monkeypatch):
    """A file made here can be given the inode of one another test had open, which the at-start proof then takes for a file this
    process may still hold: it refuses, as it should, and the test fails now and then."""
    monkeypatch.setattr(sqlite_opens, "_MAYBE_OPEN", set())


def _linked(tmp_path: Path, name: str = "store.db", mode: str = "wal") -> tuple[Path, Path]:
    """``(link, real)``: a small library made by ANOTHER process (the at-start encryption refuses a file this one had open)."""
    data, away = tmp_path / "data", tmp_path / "away"
    data.mkdir(exist_ok=True)
    away.mkdir(exist_ok=True)
    real = away / f"real-{name}"
    subprocess.run([sys.executable, "-I", "-c", MAKE, str(real), mode], check=True)
    link = data / name
    try:
        link.symlink_to(real)
    except OSError:
        pytest.skip("this system does not let the test make a link")
    return link, real


def _readable(folder: Path) -> list[str]:
    return sorted(p.name for p in folder.rglob("*") if p.is_file() and not p.is_symlink() and WORD in p.read_bytes())


@pytest.mark.parametrize("mode", ["wal", "delete"])
@pytest.mark.parametrize("how", [{}, {"library": True}, {"direct": True}, {"library": True, "direct": True}], ids=["store", "library", "store at start", "library at start"])
def test_no_unencrypted_file_stays_where_the_link_leads(tmp_path, mode, how):
    link, real = _linked(tmp_path, mode=mode)
    report = encrypt_tool.encrypt_database(link, KEY, **how)
    assert link.is_symlink() and link.resolve() == real.resolve()
    assert WORD not in real.read_bytes() and encrypt_tool._table_counts_safe(link, KEY) == {"a": 1}
    snapshot = Path(report["plaintext_snapshot"])
    assert snapshot.parent == real.parent and report["replaced_file_overwritten"] is True and report["other_names"] == 0
    assert _readable(tmp_path) == [snapshot.name], "only the copy the app names"


def test_each_store_kind_is_encrypted_behind_its_link_and_its_copies_are_named(tmp_path, monkeypatch):
    rows = []
    for sid in ("corpus", "custody", "lane:wiki"):
        link, _real = _linked(tmp_path, name=sid.replace(":", "-") + ".db")
        rows.append((sid, link))
    monkeypatch.setattr(at_rest_state, "stores", lambda main=None: rows)
    for sid, link in rows:
        encrypt_tool.encrypt_store(sid, link, KEY, main=rows[0][1], library=sid == "corpus")
        assert at_rest_state.read_record(rows[0][1])["stores"][sid]["read_back_with_key"] is True
    named = at_rest_state._plaintext_snapshots(rows)
    assert _readable(tmp_path) == named and len(named) == 3
    left = tmp_path / "away" / "real-custody.db.enc-20261224T000000Z"
    left.write_bytes(b"\x07" * 4096)
    assert enc_leftover.names() == [left.name]


def test_a_replaced_file_a_crash_left_beside_the_real_file_is_removed(tmp_path, monkeypatch):
    link, real = _linked(tmp_path)
    left = real.with_name(real.name + ".replaced-20261224T000000Z")
    shutil.copy(real, left)
    encrypt_tool.encrypt_database(link, KEY)
    monkeypatch.setattr(at_rest_state, "stores", lambda main=None: [("corpus", link)])
    assert left.name in at_rest_state._plaintext_snapshots([("corpus", link)])
    assert at_rest_state.remove_leftover_replaced(key=KEY) == 1 and not left.exists()


@pytest.mark.parametrize("target", ["nowhere", "itself", "a folder"])
def test_a_link_to_no_ordinary_file_is_refused_before_anything_is_made(tmp_path, target):
    link = tmp_path / "store.db"
    folder = tmp_path / "folder"
    folder.mkdir()
    link.symlink_to({"nowhere": tmp_path / "gone.db", "itself": link, "a folder": folder}[target])
    before = sorted(os.listdir(tmp_path))
    with pytest.raises(encrypt_tool.EncryptToolError) as refused:
        encrypt_tool.encrypt_database(link, KEY)
    assert str(refused.value) == encrypt_tool.LINK_NOT_FOLLOWED
    with pytest.raises(encrypt_tool.EncryptToolError) as refused:
        encrypt_tool.encrypt_store("custody", link, KEY)
    assert str(refused.value) == encrypt_tool.LINK_NOT_FOLLOWED
    assert sorted(os.listdir(tmp_path)) == before and link.is_symlink() and os.listdir(folder) == []


@pytest.mark.parametrize("what", ["the link", "the file"])
def test_a_link_or_file_changed_during_the_run_is_refused_and_nothing_else_is_written(tmp_path, monkeypatch, what):
    link, real = _linked(tmp_path)
    other = tmp_path / "other.db"
    shutil.copy(real, other)
    was = other.read_bytes()
    export = encrypt_tool._export

    def and_then_change(*a, **kw):
        export(*a, **kw)
        if what == "the link":
            link.unlink()
            link.symlink_to(other)
        else:
            os.replace(real, tmp_path / "moved.db")
            shutil.copy(other, real)

    monkeypatch.setattr(encrypt_tool, "_export", and_then_change)
    with pytest.raises(encrypt_tool.EncryptToolError) as refused:
        encrypt_tool.encrypt_database(link, KEY, library=True)
    assert str(refused.value) == encrypt_tool.STORE_MOVED
    assert other.read_bytes() == was and WORD in real.read_bytes()
    assert not [n for n in os.listdir(real.parent) if ".enc-" in n or ".replaced-" in n]


def test_a_refusal_after_the_log_was_removed_names_the_copy_and_keeps_it(tmp_path, monkeypatch):
    # Row 1497, first read A1: the database lost its log, so the copy made before is the complete one: said, and never offered
    from src.backup import own_net

    monkeypatch.setattr(own_net, "data_dir", lambda: tmp_path)
    link, real = _linked(tmp_path)
    calls: list[int] = []

    def holds(_self) -> bool:
        calls.append(1)
        if len(calls) == 1:  # another connection of this app left its log: it is removed, then the file turns out to have moved
            real.with_name(real.name + "-wal").write_bytes(b"saves")
        return len(calls) == 1

    monkeypatch.setattr(encrypt_tool.Pinned, "holds", holds)
    with pytest.raises(encrypt_tool.EncryptToolError) as refused:
        encrypt_tool.encrypt_database(link, KEY, library=True)
    assert str(refused.value) == encrypt_tool.STORE_MOVED_LOG_REMOVED
    (copy,) = [n for folder in (tmp_path / "data", tmp_path / "away") for n in os.listdir(folder) if n.startswith("pre-encrypt-")]
    assert own_net.may_be_the_complete_copy(copy) and not own_net.may_be_the_complete_copy("pre-encrypt-other.db")
    # said on disk BEFORE the log goes, so a kill cannot lose it; no note, no step; dropped when the swap is made
    noted: list[tuple[str, bool]] = []
    for ok, wal_there in ((False, True), (True, False)):
        calls.clear()
        noted.clear()

        def note(name, complete=True, *, _ok=ok, _wal=wal_there):
            noted.append((name[:12], complete))
            if complete:
                assert real.with_name(real.name + "-wal").exists() is _wal
            return _ok

        monkeypatch.setattr(own_net, "note_complete_copy", note)
        if ok:  # the step goes through
            monkeypatch.setattr(encrypt_tool.Pinned, "holds", lambda _self: calls.append(1) or len(calls) == 1 and bool(real.with_name(real.name + "-wal").write_bytes(b"s")) or True)
            monkeypatch.setattr(own_net, "note_complete_copy", lambda name, complete=True: noted.append((name[:12], complete)) or True)
            encrypt_tool.encrypt_database(link, KEY, library=True)
            assert noted == [("pre-encrypt-", True), ("pre-encrypt-", False)]
        else:
            with pytest.raises(encrypt_tool.EncryptToolError, match="nothing was encrypted"):
                encrypt_tool.encrypt_database(link, KEY, library=True)
            assert noted[0] == ("pre-encrypt-", True) and real.with_name(real.name + "-wal").read_bytes() == b"saves"
            real.with_name(real.name + "-wal").unlink()
    # and a later store refused for the same reason says so to the person, once
    reasons: list[str] = []
    monkeypatch.setattr(encrypt_tool, "encrypt_store", lambda *_a, **_k: (_ for _ in ()).throw(encrypt_tool.EncryptToolError(encrypt_tool.LINK_NOT_FOLLOWED)))
    assert encrypt_tool._encrypt_the_rest([("law", link), ("wiki", link)], KEY, link, {}, reasons) == ["law", "wiki"]
    assert reasons == [encrypt_tool.LINK_NOT_FOLLOWED]


def test_an_interrupt_just_after_the_log_went_keeps_the_note(tmp_path, monkeypatch):
    from src.backup import own_net

    monkeypatch.setattr(own_net, "data_dir", lambda: tmp_path)
    link, real = _linked(tmp_path)
    wal = real.with_name(real.name + "-wal")
    monkeypatch.setattr(encrypt_tool.Pinned, "holds", lambda _self: wal.write_bytes(b"saves") > 0)
    monkeypatch.setattr("src.database.shut_out.still_as", lambda *_a: True)  # row 1678's look refuses such a log; the note must hold if it is missed
    unlink = encrypt_tool._unlink_side_file

    def then_stop(path, **kw):
        unlink(path, **kw)
        raise KeyboardInterrupt

    monkeypatch.setattr(encrypt_tool, "_unlink_side_file", then_stop)
    with pytest.raises(KeyboardInterrupt):
        encrypt_tool.encrypt_database(link, KEY, library=False, keep_snapshot_on_failure=False)
    (copy,) = [n for folder in (tmp_path / "data", tmp_path / "away") for n in os.listdir(folder) if n.startswith("pre-encrypt-")]
    assert not wal.exists() and own_net.may_be_the_complete_copy(copy)


def test_a_new_log_after_the_first_went_never_withdraws_the_note(tmp_path, monkeypatch):
    from src.backup import own_net

    monkeypatch.setattr(own_net, "data_dir", lambda: tmp_path)
    link, real = _linked(tmp_path)
    wal = real.with_name(real.name + "-wal")
    monkeypatch.setattr(encrypt_tool.Pinned, "holds", lambda _self: wal.write_bytes(b"saves") > 0)  # there before, and again after
    replace = os.replace

    def refuse(a, b, **kw):
        if ".enc-" in str(a):
            raise PermissionError(13, "no")
        return replace(a, b, **kw)

    scope_os(monkeypatch, encrypt_tool, replace=refuse)
    with pytest.raises(Exception):  # noqa: B017 - whichever refusal it is
        encrypt_tool.encrypt_database(link, KEY, library=True)
    (copy,) = [n for folder in (tmp_path / "data", tmp_path / "away") for n in os.listdir(folder) if n.startswith("pre-encrypt-")]
    assert wal.exists() and own_net.may_be_the_complete_copy(copy)


def test_an_unreadable_record_leaves_no_copy_per_failed_retry(tmp_path, monkeypatch):
    from src.backup import own_net

    monkeypatch.setattr(own_net, "data_dir", lambda: tmp_path)
    link, _real = _linked(tmp_path)
    own_net._record_path().write_text("not json", encoding="utf-8")
    monkeypatch.setattr(encrypt_tool, "_export", lambda *_a, **_k: (_ for _ in ()).throw(OSError(28, "full")))
    with pytest.raises(Exception):  # noqa: B017
        encrypt_tool.encrypt_database(link, KEY, library=False, keep_snapshot_on_failure=False)
    assert not [n for folder in (tmp_path / "data", tmp_path / "away") for n in os.listdir(folder) if n.startswith("pre-encrypt-")]


def test_another_file_under_the_second_name_is_never_overwritten(tmp_path):
    link, real = _linked(tmp_path)
    pinned = file_identity.pin(link)
    planted = real.with_name(real.name + ".replaced-20261224T000000Z")
    planted.write_bytes(b"someone's file")
    assert encrypt_tool._shred_retired(planted, pinned) is False and planted.read_bytes() == b"someone's file"


def test_the_room_is_measured_beside_the_real_file(tmp_path, monkeypatch):
    link, real = _linked(tmp_path)
    asked = []
    monkeypatch.setattr(encrypt_tool, "_disk_free", lambda where: asked.append(where) or 0)
    with pytest.raises(encrypt_tool.EncryptNoRoom):
        encrypt_tool.encrypt_store("custody", link, KEY)
    assert set(asked) == {real.parent} and WORD in real.read_bytes()


def test_the_report_counts_the_other_names_of_the_file(tmp_path):
    link, real = _linked(tmp_path)
    os.link(real, tmp_path / "second-name.db")
    report = encrypt_tool.encrypt_database(link, KEY)
    assert report["other_names"] == 1 and WORD in (tmp_path / "second-name.db").read_bytes()


def test_the_repair_works_on_the_real_file_and_the_rebuild_still_sees_the_link(tmp_path, monkeypatch):
    link, real = _linked(tmp_path)
    monkeypatch.setattr(damage, "_file_paths", lambda key: (link, link.name))
    assert repair.corpus_path() == real.resolve() and rebuild.corpus_path() == link


def test_a_store_that_is_not_a_link_is_encrypted_as_before(tmp_path):
    p = tmp_path / "plain.db"
    with sqlite3.connect(p) as c:
        c.execute("create table a(t text)")
    c.close()
    report = encrypt_tool.encrypt_database(p, KEY)
    assert report["path"] == str(p) and not p.is_symlink() and report["other_names"] == 0
    assert encrypt_tool.encrypt_database(tmp_path / "absent.db", KEY)["skipped"] == "file does not exist"


def test_the_record_beside_the_link_is_the_one_a_switch_forgets(tmp_path, monkeypatch):
    from src.api import unlock

    link, real = _linked(tmp_path)
    monkeypatch.setattr(unlock, "main_db_path", lambda: link)
    assert at_rest_state.library_name(real) == link
    assert at_rest_state.library_name(tmp_path / "another.db") == tmp_path / "another.db"


def test_a_second_name_is_known_before_the_encryption(tmp_path):
    """Row 1505 (3): said before the person confirms, for unencrypted stores only."""
    from src.database import at_rest_state

    one, two, enc = tmp_path / "one.db", tmp_path / "two.db", tmp_path / "enc.db"
    for p in (one, two):
        c = sqlite3.connect(p)
        c.execute("create table t(x)")
        c.commit()
        c.close()
    enc.write_bytes(b"\x01" * 4096)
    for p in (one, enc):
        os.link(p, p.with_suffix(".second"))
    rows = [("corpus", one), ("custody", two), ("lane:wiki", enc), ("lane:law", tmp_path / "absent.db")]
    assert at_rest_state.other_names(rows) == ["corpus"]
