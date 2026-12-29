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
import sys
import time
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


# --------------------------------------------------------------------------- #
#  Security read B of #2709: the swap's refusal, end to end, and when the re-read lets it go ahead
# --------------------------------------------------------------------------- #
_REFUSE_SCRIPT = r'''
import json, os, sys
sys.path.insert(0, %(repo)r)
from src.backup import own_net
from src.backup.artifact import read_artifact
from src.backup.merge import RestoreRefused, run_restore
from src.backup.sqlite_backup import live_db_path
from src.database.session import init_db

artifact, passphrase = sys.argv[1], sys.argv[2]
init_db()
real = own_net._set_state

def refuse_activated(name, state, *a, **k):
    if state == own_net.ACTIVATED:
        raise OSError(28, "No space left on device")
    return real(name, state, *a, **k)

own_net._set_state = refuse_activated
corpus = live_db_path()
before = os.stat(corpus)
staged = read_artifact(open(artifact, "rb").read(), passphrase=passphrase)
refused = None
try:
    run_restore(staged, commit=True, reindex_imported=False, exclusive=True, should_stop=lambda: False)
except RestoreRefused as exc:
    refused = str(exc)
after = os.stat(corpus)
copies = own_net.list_copies().get("copies") or []
print(json.dumps({"refused": refused, "same_file": (before.st_dev, before.st_ino) == (after.st_dev, after.st_ino),
                  "copies": [{"deletable": c.get("deletable"), "note": c.get("note")} for c in copies],
                  "unused": own_net.UNUSED}), flush=True)
'''


@pytest.mark.skipif(sys.platform == "win32", reason="the subprocess store harness is POSIX-shaped")
def test_a_swap_whose_activated_cannot_be_written_is_refused_and_its_copy_is_offered(tmp_path):
    import json
    import subprocess

    from src.backup.merge import _ACTIVATION_UNRECORDED
    from tests.test_swap_keeps_finished_import_row819 import _env

    root = Path(__file__).resolve().parents[1]
    helper = str(root / "tests" / "torture_helper.py")
    src_dir, data = tmp_path / "src", tmp_path / "data"
    src_dir.mkdir()
    data.mkdir()
    art = tmp_path / "incoming.oobak.ooenc"
    build = subprocess.run([sys.executable, helper, "build", "B", "--artifact", str(art), "--passphrase", "r1046-pw"],
                           capture_output=True, text=True, env=_env(src_dir), timeout=300)
    assert build.returncode == 0, build.stderr[-2000:]
    seed = subprocess.run([sys.executable, helper, "build", "A"], capture_output=True, text=True, env=_env(data), timeout=300)
    assert seed.returncode == 0, seed.stderr[-2000:]
    script = tmp_path / "scenario.py"
    script.write_text(_REFUSE_SCRIPT % {"repo": str(root)}, encoding="utf-8")
    run = subprocess.run([sys.executable, str(script), str(art), "r1046-pw"], capture_output=True, text=True,
                         env=_env(data), timeout=300)
    assert run.returncode == 0, run.stderr[-3000:]
    out = json.loads(run.stdout.strip().splitlines()[-1])
    assert out["refused"] and _ACTIVATION_UNRECORDED in out["refused"], out
    assert out["same_file"], "the corpus was replaced although the swap was refused"
    assert any(c["deletable"] and c["note"] == out["unused"] for c in out["copies"]), out


def test_a_failed_activated_write_lets_the_swap_go_when_no_readable_record_still_says_made(folder, monkeypatch):
    from src.backup import own_net as own

    data, live = folder
    net = _copy(data, live)
    real_read = own.read_record

    def no_write(*a, **k):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(own, "_set_state", no_write)
    assert own.note_activation(net) is False, "a readable record still says made: refused"
    monkeypatch.setattr(own, "read_record", lambda: None)
    assert own.note_activation(net) is True, "an unreadable record offers no copy: the swap goes ahead"
    monkeypatch.setattr(own, "read_record", lambda: {**(real_read() or {}), net.name: {"state": own.ACTIVATED}})
    assert own.note_activation(net) is True, "already activated on the disk"


def test_a_mark_survives_a_change_of_the_files_times(folder, monkeypatch):
    """Security read A of #2709: the mark is matched on device, file number and size, so a change time moved by a chmod (or
    Windows times read another way) never lets the rewritten bytes read as "encrypted"."""
    import src.safety.crypto_erase as ce
    from src.database import enc_leftover as el

    data, _live = folder
    p = _leftover(data, "corpus.db", None)  # plaintext
    _unlink_fails_once(monkeypatch)
    first = el.remove_leftover(p.name)
    assert not first["removed"] and p.exists()
    os.chmod(p, 0o600)
    os.utime(p, (1_000_000_000, 1_000_000_000))  # mtime far back too: never "recent"
    rewrites = []
    real = ce.rewrite_one_file
    monkeypatch.setattr(ce, "rewrite_one_file", lambda fd, where: rewrites.append(1) or real(fd, where))
    second = el.remove_leftover(p.name)
    assert second["removed"] and rewrites == [1] and second["message"] != el.REMOVED_ENCRYPTED, second


def test_the_mark_is_written_before_the_unlink_is_tried(folder, monkeypatch):
    """Security read A of #2709: a delete that stops after the rewrite but before the unlink (the name no longer looks right)
    still leaves the mark."""
    from src.backup import own_net as own
    from src.database import enc_leftover as el

    data, _live = folder
    p = _leftover(data, "corpus.db", None)
    real_lstat = own.Folder.lstat
    real_over = own.overwrite_before_delete
    done = {"rewritten": False}

    def over(*a, **k):
        got = real_over(*a, **k)
        done["rewritten"] = True
        return got

    def lstat(self, name):
        if name == p.name and done["rewritten"]:  # the look just before the unlink
            raise OSError(5, "Input/output error")
        return real_lstat(self, name)

    monkeypatch.setattr(own, "overwrite_before_delete", over)
    monkeypatch.setattr(own.Folder, "lstat", lstat)
    first = el.remove_leftover(p.name)
    assert not first["removed"] and p.exists(), first
    done["rewritten"] = False
    assert own.overwritten_before(p.name, os.lstat(p)) is not None


def test_a_stop_inside_the_rewrite_leaves_a_mark_that_keeps_the_file_plaintext(folder, monkeypatch):
    """Delta read A on 2c99ace0a: the rewrite writes the first page first and can run for minutes; a stop inside it (here an
    exception after the first bytes are already random) must leave a mark, so the next delete rewrites again and never says
    "encrypted"."""
    import src.safety.crypto_erase as ce
    from src.backup import own_net as own
    from src.database import enc_leftover as el

    data, _live = folder
    p = _leftover(data, "corpus.db", None)  # plaintext
    real_over = own.overwrite_before_delete

    def dies_midway(folder_, name, held):
        with open(p, "r+b") as f:
            f.write(os.urandom(4096))  # the first page, as the rewrite writes it first
        raise RuntimeError("the process stopped here")

    monkeypatch.setattr(own, "overwrite_before_delete", dies_midway)
    with pytest.raises(RuntimeError):
        el.remove_leftover(p.name)
    monkeypatch.setattr(own, "overwrite_before_delete", real_over)
    assert {c["name"]: c for c in el.list_leftovers()}[p.name]["kind"] == el.PLAINTEXT
    rewrites = []
    real = ce.rewrite_one_file
    monkeypatch.setattr(ce, "rewrite_one_file", lambda fd, where: rewrites.append(1) or real(fd, where))
    second = el.remove_leftover(p.name)
    assert second["removed"] and rewrites == [1] and second["message"] != el.REMOVED_ENCRYPTED, second


def test_a_safety_copy_delete_marks_before_the_unlink_is_tried(folder, monkeypatch):
    """Delta read B on 2c99ace0a: the same ordering for a safety copy."""
    from src.backup import own_net as own

    data, live = folder
    net = _copy(data, live)
    real_lstat = own.Folder.lstat
    real_over = own.overwrite_before_delete
    done = {"rewritten": False}

    def over(*a, **k):
        got = real_over(*a, **k)
        done["rewritten"] = True
        return got

    def lstat(self, name):
        if name == net.name and done["rewritten"]:
            raise OSError(5, "Input/output error")
        return real_lstat(self, name)

    monkeypatch.setattr(own, "overwrite_before_delete", over)
    monkeypatch.setattr(own.Folder, "lstat", lstat)
    first = own.remove_copy(net.name)
    assert not first["removed"] and net.exists(), first
    done["rewritten"] = False
    mark = own.overwritten_before(net.name, os.lstat(net))
    assert mark is not None and mark["outcome"] in ("whole", "partial")


def test_a_safety_copy_stopped_inside_its_rewrite_is_still_listed_and_deletable(folder, monkeypatch):
    """Delta read B on e73f5b675: a stop inside the rewrite moves the copy's times before the record can follow them; the
    pending mark (same device, file number and size) keeps it the recorded copy, so it is listed, said plaintext, and its
    next delete rewrites it again rather than refusing it as unidentified."""
    import src.safety.crypto_erase as ce
    from src.backup import own_net as own

    data, live = folder
    net = _copy(data, live)
    real_over = own.overwrite_before_delete

    def dies_midway(folder_, name, held):
        with open(net, "r+b") as f:
            f.write(os.urandom(4096))
        st = os.stat(net)
        os.utime(net, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))  # the times moved, whatever the clock's grain
        raise RuntimeError("the process stopped here")

    monkeypatch.setattr(own, "overwrite_before_delete", dies_midway)
    with pytest.raises(RuntimeError):
        own.remove_copy(net.name)
    monkeypatch.setattr(own, "overwrite_before_delete", real_over)
    listed = own.list_copies()
    assert listed["unrecorded"] == 0
    assert {c["name"]: c for c in listed["copies"]}[net.name]["plaintext"] is True
    rewrites = []
    real = ce.rewrite_one_file
    monkeypatch.setattr(ce, "rewrite_one_file", lambda fd, where: rewrites.append(1) or real(fd, where))
    second = own.remove_copy(net.name)
    assert second["removed"] and rewrites == [1] and second["note"] == own.LIMIT_PLAIN and not net.exists(), second


@pytest.mark.parametrize("which", ["copy", "leftover"])
def test_a_rewrite_that_wrote_nothing_takes_its_pending_mark_back(folder, monkeypatch, which):
    """Delta reads A and B on e73f5b675: a rewrite refused before it wrote anything leaves no pending mark behind."""
    from src.backup import own_net as own
    from src.database import enc_leftover as el

    data, live = folder
    p = _copy(data, live) if which == "copy" else _leftover(data, "corpus.db", None)
    monkeypatch.setattr(own, "overwrite_before_delete", lambda *a, **k: own.NOT_OVERWRITTEN)
    out = own.remove_copy(p.name) if which == "copy" else el.remove_leftover(p.name)
    assert not out["removed"] and p.exists(), out
    assert own.overwritten_before(p.name, os.lstat(p)) is None
    assert p.name not in own._marks()


@pytest.mark.parametrize("which", ["copy", "leftover"])
def test_a_pending_mark_that_cannot_be_written_refuses_the_rewrite(folder, monkeypatch, which):
    """Opus read on 5bad88759: without its pending mark on the disk, a stop inside the rewrite would leave random first bytes
    that a later look calls "encrypted"; the delete refuses before writing anything instead."""
    import src.safety.file_lock as fl
    from src.backup import own_net as own
    from src.database import enc_leftover as el

    data, live = folder
    p = _copy(data, live) if which == "copy" else _leftover(data, "corpus.db", None)
    before = p.read_bytes()
    real = fl.atomic_replace

    def refuses(path, text, *a, **k):
        if own.OVERWRITTEN_KEY in text:
            raise OSError(28, "No space left on device")
        return real(path, text, *a, **k)

    monkeypatch.setattr(fl, "atomic_replace", refuses)
    out = own.remove_copy(p.name) if which == "copy" else el.remove_leftover(p.name)
    assert not out["removed"] and out["message"] == (own.NOT_OVERWRITTEN if which == "copy" else el.NOT_OVERWRITTEN), out
    assert p.read_bytes() == before


def test_a_file_written_in_place_under_a_marked_copy_name_is_not_taken_for_it(folder, monkeypatch):
    """Read A on 5bad88759: a stop inside the rewrite leaves a mark; another SQLite file then copied in place onto the name
    (same file number and size, a SQLite header) is not the app's copy any more."""
    from src.backup import own_net as own

    data, live = folder
    net = _copy(data, live)
    original = net.read_bytes()

    def dies_midway(folder_, name, held):
        with open(net, "r+b") as f:
            f.write(os.urandom(4096))
        raise RuntimeError("the process stopped here")

    monkeypatch.setattr(own, "overwrite_before_delete", dies_midway)
    with pytest.raises(RuntimeError):
        own.remove_copy(net.name)
    with open(net, "r+b") as f:  # what cp does onto an existing name: same file, rewritten in place
        f.write(original)
    st = os.stat(net)
    os.utime(net, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))
    listed = own.list_copies()
    assert listed["unrecorded"] == 1 and not listed["copies"]
    out = own.remove_copy(net.name)
    assert not out["removed"] and out["message"] == own.NOT_IDENTIFIED and net.read_bytes() == original


def test_a_mark_of_an_earlier_file_under_the_name_lends_it_nothing(folder):
    """Delta read A on e73f5b675: what a mark of another file under the same name said is not inherited."""
    from src.backup import own_net as own

    data, _live = folder
    p = _leftover(data, "corpus.db", _CIPHER_HEAD)
    st = os.lstat(p)
    stale = os.stat_result((st.st_mode, st.st_ino + 1, st.st_dev, 1, 0, 0, st.st_size, 0, 0, 0))
    assert own.note_overwritten(p.name, stale, "partial", True)
    assert own.note_overwritten(p.name, st, "pending", False)
    assert own._marks()[p.name]["plain"] is False


@pytest.mark.skipif(os.name == "nt", reason="fcntl locks are POSIX")
def test_a_second_name_of_the_library_in_use_is_listed_and_refused_with_its_locks_kept(folder):
    """Row 1721: closing any descriptor on the library's file drops this process's locks on it."""
    import subprocess
    import sys

    from src.database import enc_leftover as el

    data, live = folder
    second = data / "corpus.db.enc-20260101T000000Z"
    os.link(live, second)
    os.utime(live, (time.time() - 3600,) * 2)
    take = "import sqlite3, sys; sqlite3.connect(sys.argv[1], timeout=0).execute('BEGIN IMMEDIATE')"

    def refused() -> bool:
        return "locked" in subprocess.run([sys.executable, "-c", take, str(live)], capture_output=True, text=True, timeout=60).stderr

    con = sqlite3.connect(live, isolation_level=None)
    try:
        con.execute("BEGIN IMMEDIATE")
        assert refused()
        assert [(f["name"], f["kind"]) for f in el.list_leftovers()] == [(second.name, el.PLAINTEXT)]
        assert refused(), "the list gave the library's locks away"
        assert el.remove_leftover(second.name)["message"] == el.NOT_IDENTIFIED and second.exists()
        assert refused(), "the refused delete gave the library's locks away"
        con.execute("ROLLBACK")
    finally:
        con.close()
