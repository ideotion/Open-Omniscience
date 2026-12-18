"""Rows 1046 and 1048 (R1035, R1036, amended by R1039): the copies a stopped restore or an interrupted encryption leaves behind.

1046: a pre-restore safety copy whose restore stopped before its swap (record still "made", the live corpus still the very file it
was when the copy ended) is offered for deletion by hand; anything less certain keeps it held. 1048: a ``<store>.enc-<time>`` copy
is found beside the stores, listed with what its own first bytes say, and deleted only by the user, refused while an encryption runs
or when it is a store in use. Both: a plaintext or unread copy is overwritten through the erase's own per-file rewrite before its
name goes, in the erase's words; an encrypted one is removed. Never removed automatically.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
"""

from __future__ import annotations

import os
import shutil
import sqlite3
from pathlib import Path

import pytest

_CIPHER_HEAD = bytes(range(16, 32)) * 64  # not SQLite's header: what an encrypted file's first bytes look like


@pytest.fixture()
def folder(tmp_path, monkeypatch):
    import src.backup.own_net as own
    import src.backup.sqlite_backup as sb
    from src.database import at_rest_state

    data = tmp_path / "data"
    data.mkdir()
    live = data / "corpus.db"
    con = sqlite3.connect(live)
    con.execute("CREATE TABLE t(x)")
    con.execute("INSERT INTO t VALUES (1)")
    con.commit()
    con.close()
    monkeypatch.setattr(own, "data_dir", lambda: data)
    monkeypatch.setattr(sb, "live_db_path", lambda: live)
    monkeypatch.setattr(own, "_OWN", {})
    monkeypatch.setattr(at_rest_state, "forget_copy", lambda p: None)
    monkeypatch.setattr(at_rest_state, "stores", lambda main=None: [("corpus", live), ("custody", data / "custody_log.db")])
    import src.backup.merge as merge

    monkeypatch.setattr(merge, "unverified_activation", lambda: None)
    return data, live


_n = [0]


def _copy(data: Path, live: Path) -> Path:
    from src.backup import own_net as own

    _n[0] += 1
    net = data / f"pre-restore-20261216T10{_n[0] // 60:02d}{_n[0] % 60:02d}Z.db"
    shutil.copyfile(live, net)
    own.note_made(net)
    own._OWN.clear()  # the run that made it is over (a later start)
    return net


def _swap(live: Path) -> None:
    """What a restore's swap does: another file is put at the corpus's name."""
    tmp = live.with_name("incoming.db")
    shutil.copyfile(live, tmp)
    os.replace(tmp, live)


# ----------------------------------------------------------------------------------------------------------------- row 1046 ---


def test_a_copy_whose_restore_never_swapped_is_offered_with_its_reason(folder):
    from src.backup import own_net as own

    data, live = folder
    net = _copy(data, live)
    assert own.read_record()[net.name]["live"] == [os.stat(live).st_dev, os.stat(live).st_ino]
    got = {c["name"]: c for c in own.list_copies()["copies"]}[net.name]
    assert got["deletable"] and got["reason"] is None and got["note"] == own.UNUSED


def test_a_swap_since_the_copy_holds_it_again(folder):
    from src.backup import own_net as own

    data, live = folder
    net = _copy(data, live)
    _swap(live)
    got = {c["name"]: c for c in own.list_copies()["copies"]}[net.name]
    assert not got["deletable"] and got["reason"] == own.LATEST_UNFINISHED and got["note"] is None
    assert own.remove_copy(net.name)["message"] == own.LATEST_UNFINISHED and net.exists()


@pytest.mark.parametrize("how", ["activated", "no_live", "this_run", "named_owed", "unreadable_owed", "live_unread"])
def test_anything_less_certain_keeps_it_held(folder, monkeypatch, how):
    from src.backup import own_net as own

    data, live = folder
    net = _copy(data, live)
    if how == "activated":
        own._set_state(net.name, own.ACTIVATED)
    elif how == "no_live":  # a copy recorded by an earlier version
        rec = own.read_record()
        rec[net.name].pop("live")
        (data / own.RECORD_NAME).write_text(__import__("json").dumps(rec), encoding="utf-8")
    elif how == "this_run":
        own._OWN[str(net)] = own._Own(str(net), own._file_id(os.stat(net)), None)
    elif how == "named_owed":
        import src.backup.merge as merge

        monkeypatch.setattr(merge, "unverified_activation", lambda: {"since": "x", "safety_net": str(net)})
    elif how == "unreadable_owed":
        import src.backup.merge as merge

        monkeypatch.setattr(merge, "unverified_activation", lambda: {"since": None, "safety_net": None, "unreadable": True})
    else:
        monkeypatch.setattr(own, "_live_ident", lambda: None)
    got = {c["name"]: c for c in own.list_copies()["copies"]}[net.name]
    assert not got["deletable"] and got["note"] is None
    assert own.remove_copy(net.name)["removed"] is False and net.exists()


def test_a_plaintext_copy_is_overwritten_through_the_erase_rewrite_then_removed(folder, monkeypatch):
    import src.safety.crypto_erase as ce
    from src.backup import own_net as own

    data, live = folder
    net = _copy(data, live)
    seen: list[bytes] = []
    real = ce.rewrite_one_file

    def spy(fd, where):
        got = real(fd, where)
        seen.append(os.pread(fd, 16, 0) if hasattr(os, "pread") else b"")
        return got

    monkeypatch.setattr(ce, "rewrite_one_file", spy)
    out = own.remove_copy(net.name)
    assert out["removed"] and out["overwritten"] == "whole" and not net.exists()
    assert out["message"] == own.OVERWRITTEN and out["note"] == own.LIMIT_PLAIN
    assert len(seen) == 1 and (not seen[0] or seen[0] != b"SQLite format 3\x00"), "the bytes were rewritten before the unlink"
    assert net.name not in own.read_record()


def test_a_stopped_rewrite_is_partial_and_nothing_written_keeps_the_file(folder, monkeypatch):
    import src.safety.crypto_erase as ce
    from src.backup import own_net as own

    data, live = folder
    a, b = _copy(data, live), _copy(data, live)
    monkeypatch.setattr(ce, "rewrite_one_file", lambda fd, where: (4096, 8192, "reserve"))
    out = own.remove_copy(a.name)
    assert out["removed"] and out["message"] == own.PARTIAL and out["overwritten"] == "partial" and not a.exists()
    monkeypatch.setattr(ce, "rewrite_one_file", lambda fd, where: (0, 8192, "write_failed"))
    out = own.remove_copy(b.name)
    assert not out["removed"] and out["message"] == own.NOT_OVERWRITTEN and b.exists()


def test_an_encrypted_copy_is_removed_without_a_rewrite_and_never_called_erased(folder, monkeypatch):
    import src.safety.crypto_erase as ce
    from src.backup import own_net as own

    data, live = folder
    net = _copy(data, live)
    with open(net, "r+b") as fh:
        fh.write(_CIPHER_HEAD[:16])
    own._set_state(net.name, own.MADE, {"file": list(own._file_id(os.stat(net)))})
    monkeypatch.setattr(ce, "rewrite_one_file", lambda fd, where: pytest.fail("an encrypted copy is not rewritten"))
    out = own.remove_copy(net.name)
    assert out["removed"] and out["message"] in (own.DELETED, own.DELETED_FREED) and "overwritten" not in out


def test_the_words_never_overclaim():
    from src.backup import own_net as own
    from src.database import enc_leftover as el

    for msg in (own.OVERWRITTEN, own.PARTIAL, own.LIMIT_PLAIN, own.LIMIT_UNREAD, own.NOT_OVERWRITTEN, own.UNUSED,
                own.OVERWRITTEN_NOT_DELETED, el.REMOVED_ENCRYPTED, el.OVERWRITTEN, el.PARTIAL, el.NOT_OVERWRITTEN,
                el.OVERWRITTEN_NOT_DELETED, el.IS_A_STORE, el.BUSY, el.NOT_IDENTIFIED):
        low = msg.lower()
        assert not any(w in low for w in ("erased", "destroy", "securely", "wiped", "shred", "unrecoverable")), msg
    assert "possibly incomplete" in el.REMOVED_ENCRYPTED and "copy-on-write" in own.LIMIT_PLAIN


# ----------------------------------------------------------------------------------------------------------------- row 1048 ---


def _leftover(data: Path, store: str, head: bytes | None) -> Path:
    p = data / f"{store}.enc-20261216T101010Z"
    if head is None:
        shutil.copyfile(data / store, p)
    else:
        p.write_bytes(head if len(head) < 16 else head + b"\0" * 4096)  # under 16 bytes: its first bytes cannot be read whole
    old = p.stat().st_mtime - 3600  # an hour old: no encryption in another process is still writing it
    os.utime(p, (old, old))
    return p


def test_leftovers_are_found_beside_their_store_and_described_by_their_own_bytes(folder):
    from src.database import at_rest_state
    from src.database import enc_leftover as el

    data, live = folder
    enc = _leftover(data, "corpus.db", _CIPHER_HEAD)
    plain = data / "custody_log.db.enc-20261216T101011Z"
    shutil.copyfile(live, plain)
    (data / "other.db.enc-20261216T101012Z").write_bytes(b"x" * 64)  # beside no store: not ours
    (data / "corpus.db.enc-latest").write_bytes(b"x" * 64)  # not the shape
    got = {c["name"]: c for c in el.list_leftovers()}
    assert set(got) == {enc.name, plain.name}
    assert got[enc.name]["kind"] == el.ENCRYPTED and got[enc.name]["store"] == "corpus"
    assert got[plain.name]["kind"] == el.PLAINTEXT, "SQLite's header vetoes the encrypted claim (R892)"
    assert all("/" not in str(v) and "\\" not in str(v) for c in got.values() for v in c.values())
    assert sorted(at_rest_state._export_leftovers()) == sorted(got)


def test_an_encrypted_leftover_is_removed_in_its_own_words(folder, monkeypatch):
    import src.safety.crypto_erase as ce
    from src.database import enc_leftover as el

    data, _live = folder
    p = _leftover(data, "corpus.db", _CIPHER_HEAD)
    monkeypatch.setattr(ce, "rewrite_one_file", lambda fd, where: pytest.fail("an encrypted leftover is not rewritten"))
    out = el.remove_leftover(p.name)
    assert out["removed"] and out["message"] == el.REMOVED_ENCRYPTED and not p.exists()


@pytest.mark.parametrize("head", [None, b"short"])
def test_a_plaintext_or_unread_leftover_is_overwritten_first(folder, head):
    from src.backup import own_net as own
    from src.database import enc_leftover as el

    data, _live = folder
    p = _leftover(data, "corpus.db", head)
    out = el.remove_leftover(p.name)
    assert out["removed"] and out["message"] == el.OVERWRITTEN and not p.exists()
    assert out["note"] == (own.LIMIT_PLAIN if head is None else own.LIMIT_UNREAD)


def test_the_delete_refuses_while_an_encryption_or_a_listed_job_runs(folder, monkeypatch):
    import src.database.encrypt_tool as et
    from src.database import enc_leftover as el

    data, _live = folder
    p = _leftover(data, "corpus.db", _CIPHER_HEAD)
    with et._exporting():
        assert et.export_running()
        out = el.remove_leftover(p.name)
    assert not out["removed"] and out["message"] == el.BUSY and p.exists()
    assert not et.export_running()
    out = el.remove_leftover(p.name, busy=["a restore"])
    assert out["message"] == el.BUSY and p.exists()


def test_a_store_in_use_is_never_deleted_as_a_leftover(folder, monkeypatch, tmp_path):
    from src.database import at_rest_state
    from src.database import enc_leftover as el

    data, live = folder
    p = _leftover(data, "corpus.db", _CIPHER_HEAD)
    # a configured store path that leads to that very file (a link), as an open store would
    other = tmp_path / "elsewhere.db"
    try:
        other.symlink_to(p)
    except (OSError, NotImplementedError):
        pytest.skip("no symlinks here")
    monkeypatch.setattr(at_rest_state, "stores", lambda main=None: [("corpus", live), ("lane:law", other)])
    out = el.remove_leftover(p.name)
    assert not out["removed"] and out["message"] == el.IS_A_STORE and p.exists()


def test_a_second_name_or_a_refused_name_deletes_nothing(folder):
    from src.database import enc_leftover as el

    data, _live = folder
    p = _leftover(data, "corpus.db", _CIPHER_HEAD)
    os.link(p, data / "keep-me.bin")
    assert el.remove_leftover(p.name)["message"] == el.NOT_IDENTIFIED and p.exists()
    for bad in ("../corpus.db.enc-20261216T101010Z", "corpus.db", "corpus.db.enc-20261216T101010Z\n", 7):
        out = el.remove_leftover(bad)  # type: ignore[arg-type]
        assert not out["removed"] and out["name"] is None


def test_the_route_needs_a_confirmation(folder):
    from fastapi import HTTPException

    from src.api import backup_v2 as bv

    with pytest.raises(HTTPException) as got:
        bv.leftover_copy_delete(bv.SafetyCopyDeleteBody(name="corpus.db.enc-20261216T101010Z"))
    assert got.value.status_code == 400


def test_the_list_route_carries_the_leftovers(folder, monkeypatch):
    from src.api import backup_v2 as bv

    data, _live = folder
    p = _leftover(data, "corpus.db", _CIPHER_HEAD)
    monkeypatch.setattr(bv, "_safety_copy_busy", lambda: [])
    out = bv.safety_copies_list()
    assert [c["name"] for c in out["leftovers"]] == [p.name]


# ------------------------------------------------------------------------------------------ security reads A and B (follow-ups) ---


def _unlink_fails_once(monkeypatch):
    from src.backup import own_net as own

    real = own.Folder.unlink
    calls = {"n": 0}

    def unlink(self, name):
        calls["n"] += 1
        if calls["n"] == 1:
            raise PermissionError(13, "Permission denied")
        return real(self, name)

    monkeypatch.setattr(own.Folder, "unlink", unlink)


def _handle_times_differ(monkeypatch, module):
    """Row 591's Windows behaviour, on any OS: a stat of an open handle gives other times than a stat by name."""
    from tests.os_scope import scope_os

    real = os.fstat

    def fstat(fd):
        st = real(fd)
        fields = list(st)
        fields[8] += 3  # st_mtime (whole seconds); the _ns fields follow it below
        out = os.stat_result(fields, {"st_mtime_ns": st.st_mtime_ns + 3_000_000_000, "st_ctime_ns": st.st_ctime_ns + 7})
        return out

    scope_os(monkeypatch, module, fstat=fstat)


@pytest.mark.parametrize("handle_times_differ", [False, True])
@pytest.mark.parametrize("partial", [False, True])
def test_a_retry_after_a_failed_unlink_rewrites_again_and_never_says_encrypted(folder, monkeypatch, partial, handle_times_differ):
    import src.safety.crypto_erase as ce
    from src.database import enc_leftover as el

    data, _live = folder
    p = _leftover(data, "corpus.db", None)  # plaintext
    orig = ce.rewrite_one_file
    if partial:
        real = ce.rewrite_one_file
        monkeypatch.setattr(ce, "rewrite_one_file", lambda fd, where: (real(fd, where)[0], 10**12, "reserve"))
    _unlink_fails_once(monkeypatch)
    first = el.remove_leftover(p.name)
    assert not first["removed"] and p.exists()
    assert first["message"] == (el.PARTIAL_NOT_DELETED if partial else el.OVERWRITTEN_NOT_DELETED)
    assert {c["name"]: c for c in el.list_leftovers()}[p.name]["kind"] == el.PLAINTEXT, "what it was first said to be"
    rewrites = []
    monkeypatch.setattr(ce, "rewrite_one_file", lambda fd, where: rewrites.append(1) or orig(fd, where))
    if handle_times_differ:
        _handle_times_differ(monkeypatch, el)
    second = el.remove_leftover(p.name)
    assert second["removed"] and rewrites == [1] and second["message"] == el.OVERWRITTEN and not p.exists()
    assert second["message"] != el.REMOVED_ENCRYPTED


@pytest.mark.parametrize("handle_times_differ", [False, True])
def test_a_safety_copy_retry_keeps_its_plaintext_word(folder, monkeypatch, handle_times_differ):
    import src.safety.crypto_erase as ce
    from src.backup import own_net as own

    data, live = folder
    net = _copy(data, live)
    _unlink_fails_once(monkeypatch)
    first = own.remove_copy(net.name)
    assert not first["removed"] and first["message"] == own.OVERWRITTEN_NOT_DELETED and net.exists()
    assert {c["name"]: c for c in own.list_copies()["copies"]}[net.name]["plaintext"] is True
    rewrites = []
    real = ce.rewrite_one_file
    monkeypatch.setattr(ce, "rewrite_one_file", lambda fd, where: rewrites.append(1) or real(fd, where))
    if handle_times_differ:
        _handle_times_differ(monkeypatch, own)
    second = own.remove_copy(net.name)
    assert second["removed"] and rewrites == [1] and second["note"] == own.LIMIT_PLAIN
    assert own.OVERWRITTEN_KEY not in own.read_record() or net.name not in own.read_record()[own.OVERWRITTEN_KEY]


def test_a_leftover_written_to_minutes_ago_is_left_alone(folder):
    from src.database import enc_leftover as el

    data, _live = folder
    p = _leftover(data, "corpus.db", _CIPHER_HEAD)
    os.utime(p, None)  # just written: an encryption in another process may still be making it
    out = el.remove_leftover(p.name)
    assert not out["removed"] and out["message"] == el.RECENT and p.exists()


def test_the_swap_waits_for_activated_on_the_disk(folder, monkeypatch):
    import inspect

    import src.backup.merge as merge
    from src.backup import own_net as own

    data, live = folder
    net = _copy(data, live)

    def no_write(*a, **k):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(own, "_set_state", no_write)
    assert own.note_activation(net) is False
    monkeypatch.undo()
    assert own.note_activation(None) is True
    src = inspect.getsource(merge)
    at = src.index("_own_net().note_activation(")
    assert "is False" in src[at: at + 120] and "raise RestoreRefused(_ACTIVATION_UNRECORDED)" in src[at: at + 600]
    assert src.index("raise RestoreRefused(_ACTIVATION_UNRECORDED)") < src.index("_carry_and_swap(working, target, report")
