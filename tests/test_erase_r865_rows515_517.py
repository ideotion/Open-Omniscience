"""Rows 515-517 (R865), the uninstall watcher's erase, run as the detached script it is.

515: the last line says "crypto-erase: DB salt pages destroyed" only under R820's evidence (the record read by the app names the
very file, by device and inode, AND the handle that overwrote it read a header that is not SQLite's); SQLite's own header makes
it "overwritten" (R815, rewritten whole); anything else "overwritten; encryption could not be determined".
516: what is not a regular file is never followed and never "wiped": a link is removed as a link, its target untouched, and any
other kind is left; both are counted and make the result "may be incomplete".
517: the columnar store's salt file outside the data folder is written only when every name of it is in its own folder.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from src.database.connect import read_at
from tests._watcher_script import watcher_file

posix_only = pytest.mark.skipif(os.name != "posix", reason="links, FIFOs and hard links (POSIX)")
_MAGIC = b"SQLite format 3\x00"


def _watch(tmp_path: Path, plan: dict, prelude: str = "") -> str:
    from src.safety.uninstall import _WATCHER_SRC

    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait()
    home = tmp_path / "home" / "jane.doe"
    home.mkdir(parents=True, exist_ok=True)
    env = {**os.environ, "HOME": str(home), "USERPROFILE": str(home)}
    plan = {"audit_log": str(tmp_path / "audit.log"), **plan}
    # rows 519/587: the plan and its evidence go over stdin as one line, as _default_spawn sends them, never in the command line
    subprocess.run([sys.executable, watcher_file(prelude + _WATCHER_SRC), str(dead.pid)], timeout=120, check=True, env=env,
                   input=(json.dumps(plan) + "\n").encode("ascii"))
    return (tmp_path / "audit.log").read_text(encoding="utf-8")


def _data(tmp_path: Path) -> Path:
    d = tmp_path / "oo-data"
    d.mkdir()
    return d


def _ident(p: Path) -> list[int]:
    st = os.stat(p)
    return [st.st_dev, st.st_ino]


def _ev(p: Path, head: bytes | None = None) -> dict:
    """The app's evidence for the file at p as _db_evidence makes it (row 519): its identity and a MAC of its 16 bytes."""
    import hashlib
    import hmac

    key = os.urandom(32)
    head = p.read_bytes()[:16] if head is None else head
    return {"ident": _ident(p), "bind_key": key.hex(), "mac": hmac.new(key, head, hashlib.sha256).hexdigest()}


# -- row 515 ---------------------------------------------------------------------------------------------------------------


def test_destroyed_only_with_the_record_naming_the_very_file(tmp_path):
    data = _data(tmp_path)
    db = data / "open_omniscience.db"
    db.write_bytes(os.urandom(16) + b"E" * 8176)
    text = _watch(tmp_path, {"wipe_data_dir": str(data), "main_db_name": db.name, "db_evidence": _ev(db)})
    assert "crypto-erase: DB salt pages destroyed" in text, text
    assert "INCOMPLETE" not in text and not db.exists(), text


def test_an_encrypted_looking_header_without_evidence_is_undetermined(tmp_path):
    data = _data(tmp_path)
    db = data / "open_omniscience.db"
    db.write_bytes(os.urandom(16) + b"E" * 8176)
    text = _watch(tmp_path, {"wipe_data_dir": str(data), "main_db_name": db.name})
    assert "salt pages destroyed" not in text and "overwritten; encryption could not be determined" in text, text


def test_evidence_for_another_file_is_never_taken(tmp_path):
    data = _data(tmp_path)
    db = data / "open_omniscience.db"
    db.write_bytes(os.urandom(16) + b"E" * 8176)
    other = tmp_path / "other.bin"
    other.write_bytes(b"x")
    text = _watch(tmp_path, {"wipe_data_dir": str(data), "main_db_name": db.name, "db_evidence": _ev(other)})
    assert "salt pages destroyed" not in text and "encryption could not be determined" in text, text


def test_a_plaintext_header_is_overwritten_whole_never_destroyed(tmp_path):
    data = _data(tmp_path)
    db = data / "open_omniscience.db"
    body = _MAGIC + b"secret-article-text " * 2000
    db.write_bytes(body)
    # the record cannot vouch for a plaintext file: even a matching identity never makes it "destroyed"
    text = _watch(tmp_path, {"wipe_data_dir": str(data), "main_db_name": db.name, "db_evidence": _ev(db)})
    assert "salt pages destroyed" not in text, text
    assert "files, overwritten; " in text and "could not be determined" not in text, text
    assert not db.exists()


@posix_only
def test_a_plaintext_store_is_rewritten_past_its_first_page(tmp_path):
    """R815: the whole file, read back through a second name the test keeps open as a descriptor (the file outlives its unlink)."""
    data = _data(tmp_path)
    db = data / "open_omniscience.db"
    body = _MAGIC + b"secret-article-text " * 2000
    db.write_bytes(body)
    fd = os.open(db, os.O_RDONLY | getattr(os, "O_BINARY", 0))
    try:
        text = _watch(tmp_path, {"wipe_data_dir": str(data), "main_db_name": db.name})
        after = read_at(fd, len(body), 0)
    finally:
        os.close(fd)
    assert b"secret-article-text" not in after, "every page rewritten, not only the first"
    assert "files, overwritten; " in text, text


def test_no_main_database_is_undetermined(tmp_path):
    data = _data(tmp_path)
    (data / "notes.txt").write_bytes(b"n" * 100)
    text = _watch(tmp_path, {"wipe_data_dir": str(data)})
    assert "salt pages destroyed" not in text and "encryption could not be determined" in text, text


# -- row 516 ---------------------------------------------------------------------------------------------------------------


@posix_only
def test_a_link_at_an_app_name_is_removed_as_a_link_and_its_target_kept(tmp_path):
    data = _data(tmp_path)
    target = tmp_path / "operator.duckdb"
    target.write_bytes(b"T" * 8192)
    os.symlink(target, data / "analytics.duckdb")
    text = _watch(tmp_path, {"wipe_data_dir": str(data)})
    assert target.read_bytes() == b"T" * 8192, "never followed, never written"
    assert "link removed, its target was not touched: 1 link(s)" in text, text
    assert "THE ERASE MAY BE INCOMPLETE" in text and "salt pages destroyed" not in text, text
    assert "(0/1 files" in text, "a link is never counted as wiped: " + text


@posix_only
def test_a_link_in_a_folder_the_app_does_not_own_is_removed_as_a_link(tmp_path):
    data = _data(tmp_path)
    target = tmp_path / "operator.db"
    target.write_bytes(b"T" * 8192)
    os.symlink(target, data / "open_omniscience.db")
    only = {"names": ["open_omniscience.db"], "prefixes": [], "suffixes": [], "strip": "^$", "reason": "test"}
    text = _watch(tmp_path, {"wipe_data_dir": str(data), "app_only": only})
    assert target.read_bytes() == b"T" * 8192
    assert not os.path.lexists(data / "open_omniscience.db"), "the link itself is removed"
    assert "link removed, its target was not touched" in text and "THE ERASE MAY BE INCOMPLETE" in text, text


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="FIFOs")
def test_a_fifo_is_never_opened_and_is_counted(tmp_path):
    data = _data(tmp_path)
    only = {"names": ["custody_log.db"], "prefixes": [], "suffixes": [], "strip": "^$", "reason": "test"}
    os.mkfifo(data / "custody_log.db")
    text = _watch(tmp_path, {"wipe_data_dir": str(data), "app_only": only})
    assert os.path.exists(data / "custody_log.db"), "left where it is"
    assert "left 1 item(s) in <data> that are not regular files" in text and "THE ERASE MAY BE INCOMPLETE" in text, text


@posix_only
def test_a_link_in_the_columnar_store_is_never_wiped(tmp_path):
    data = _data(tmp_path)
    store = tmp_path / "store"
    store.mkdir()
    target = tmp_path / "operator.bin"
    target.write_bytes(b"T" * 8192)
    os.symlink(target, store / "analytics.duckdb")
    text = _watch(tmp_path, {"wipe_data_dir": str(data), "wipe_store_dir": str(store)})
    assert target.read_bytes() == b"T" * 8192 and not os.path.lexists(store / "analytics.duckdb")
    assert "link removed, its target was not touched: 1 link(s) in the columnar store" in text, text
    assert "removed columnar store" in text and "wiped columnar store" not in text, text


# -- row 517 ---------------------------------------------------------------------------------------------------------------


@posix_only
def test_a_store_salt_file_with_a_name_elsewhere_is_never_written(tmp_path):
    data = _data(tmp_path)
    store = tmp_path / "store"
    store.mkdir()
    victim = tmp_path / "operator-file.bin"
    victim.write_bytes(b"V" * 8192)
    os.link(victim, store / "analytics.duckdb.kdf")
    text = _watch(tmp_path, {"wipe_data_dir": str(data), "wipe_store_dir": str(store)})
    assert victim.read_bytes() == b"V" * 8192, "never written through the other name"
    assert not (store / "analytics.duckdb.kdf").exists(), "the app's own name is removed"
    assert "may be incomplete: another name for this file exists (count: 1)" in text, text
    assert "removed columnar store" in text and "wiped columnar store" not in text, text


@posix_only
def test_a_store_salt_file_whose_names_are_all_in_its_folder_is_overwritten(tmp_path):
    data = _data(tmp_path)
    store = tmp_path / "store"
    store.mkdir()
    kdf = store / "analytics.duckdb.kdf"
    kdf.write_bytes(b"K" * 4096)
    os.link(kdf, store / "analytics.duckdb.kdf.bak")
    text = _watch(tmp_path, {"wipe_data_dir": str(data), "wipe_store_dir": str(store)})
    assert (store / "analytics.duckdb.kdf.bak").read_bytes() != b"K" * 4096, "overwritten through both names"
    assert "another name for this file exists" not in text and "wiped columnar store" in text, text
    assert "also had another name in its folder and was overwritten all the same (count: 1)" in text, "with the note: " + text


@posix_only
def test_a_link_to_a_folder_inside_the_data_folder_is_counted(tmp_path):
    data = _data(tmp_path)
    (data / "sub").mkdir()
    outside = tmp_path / "operator-folder"
    outside.mkdir()
    (outside / "keep.txt").write_bytes(b"k" * 100)
    os.symlink(outside, data / "sub" / "linked")
    text = _watch(tmp_path, {"wipe_data_dir": str(data)})
    assert (outside / "keep.txt").read_bytes() == b"k" * 100, "never followed"
    assert "link removed, its target was not touched: 1 link(s)" in text and "THE ERASE MAY BE INCOMPLETE" in text, text


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="FIFOs")
def test_a_fifo_in_an_owned_folder_is_removed_with_it_never_wiped(tmp_path):
    data = _data(tmp_path)
    os.mkfifo(data / "open_omniscience.db-wal")
    text = _watch(tmp_path, {"wipe_data_dir": str(data)})
    assert "removed with the folder, not overwritten: 1 item(s) in <data> that are not regular files" in text, text
    assert "(0/1 files" in text and "THE ERASE MAY BE INCOMPLETE" in text, text


def test_the_app_side_evidence_never_carries_file_bytes(tmp_path, monkeypatch):
    from src.safety import uninstall

    data = _data(tmp_path)
    db = data / "open_omniscience.db"
    db.write_bytes(_MAGIC + b"x" * 100)
    monkeypatch.setattr("src.api.unlock.main_db_path", lambda **k: db)
    out = uninstall._db_evidence(str(data))
    assert out == {"main_db_name": "open_omniscience.db"}, "a plaintext header is never evidence"
    deeper = data / "sub"
    deeper.mkdir()
    monkeypatch.setattr("src.api.unlock.main_db_path", lambda **k: deeper / "x.db")
    (deeper / "x.db").write_bytes(b"y")
    assert uninstall._db_evidence(str(data)) == {}


def test_a_broad_folder_with_the_database_deeper_gets_the_neutral_limit(tmp_path, monkeypatch):
    from src.safety import uninstall

    data = _data(tmp_path)
    deeper = data / "sub"
    deeper.mkdir()
    (deeper / "x.db").write_bytes(os.urandom(4096))
    monkeypatch.setattr("src.api.unlock.main_db_path", lambda **k: deeper / "x.db")
    assert uninstall._overwrite_note(str(data), broad=True) == uninstall.OVERWRITE_LIMIT_DATA_FOLDER
    assert uninstall._overwrite_note(str(data), broad=False) != uninstall.OVERWRITE_LIMIT_DATA_FOLDER


# -- rows 518 and 519 (R866 i, ii) -----------------------------------------------------------------------------------------


def test_a_reused_identity_without_the_binding_is_never_destroyed(tmp_path):
    """Row 519: the identity matches, the 16 bytes do not (a new file on a reused inode): no claim, the overwrite still runs."""
    data = _data(tmp_path)
    db = data / "open_omniscience.db"
    db.write_bytes(os.urandom(16) + b"E" * 8176)
    text = _watch(tmp_path, {"wipe_data_dir": str(data), "main_db_name": db.name, "db_evidence": _ev(db, head=os.urandom(16))})
    assert "salt pages destroyed" not in text and "overwritten; encryption could not be determined" in text, text
    assert not db.exists()


def test_a_damaged_binding_is_no_claim(tmp_path):
    data = _data(tmp_path)
    db = data / "open_omniscience.db"
    db.write_bytes(os.urandom(16) + b"E" * 8176)
    ev = {**_ev(db), "mac": "zz" * 32}
    text = _watch(tmp_path, {"wipe_data_dir": str(data), "main_db_name": db.name, "db_evidence": ev})
    assert "salt pages destroyed" not in text and "encryption could not be determined" in text, text


@posix_only
def test_a_main_database_name_linked_to_an_operator_file_is_never_written(tmp_path):
    """Row 518: with another name and no evidence naming it, nothing is written through the name; its own name goes."""
    data = _data(tmp_path)
    victim = tmp_path / "operator-photo.jpg"
    body = b"\xff\xd8\xff\xe0" + b"J" * 8188
    victim.write_bytes(body)
    os.link(victim, data / "open_omniscience.db")
    text = _watch(tmp_path, {"wipe_data_dir": str(data), "main_db_name": "open_omniscience.db"})
    assert victim.read_bytes() == body, "never written through the other name"
    assert not (data / "open_omniscience.db").exists()
    assert "copies that may hold articles and the salt of their key were left" in text, text
    assert "THE ERASE" in text and "salt pages destroyed" not in text, text


@posix_only
def test_the_main_database_with_another_name_is_written_when_the_evidence_names_it(tmp_path):
    data = _data(tmp_path)
    db = data / "open_omniscience.db"
    db.write_bytes(os.urandom(16) + b"E" * 8176)
    twin = tmp_path / "twin.db"
    os.link(db, twin)
    head = twin.read_bytes()[:16]
    text = _watch(tmp_path, {"wipe_data_dir": str(data), "main_db_name": db.name, "db_evidence": _ev(db)})
    assert twin.read_bytes()[:16] != head, "page 1 overwritten through both names"
    assert "overwritten all the same (count: 1)" in text, text


def test_the_evidence_payload_carries_a_mac_never_the_bytes(tmp_path, monkeypatch):
    import hashlib
    import hmac

    from src.database import at_rest_state
    from src.safety import uninstall

    data = _data(tmp_path)
    db = data / "open_omniscience.db"
    salt = os.urandom(16)
    db.write_bytes(salt + b"E" * 4080)
    monkeypatch.setattr("src.api.unlock.main_db_path", lambda **k: db)
    monkeypatch.setattr(at_rest_state, "claim_with_evidence", lambda main=None: ("encrypted", "record"))
    out = uninstall._db_evidence(str(data))
    ev = out["db_evidence"]
    assert ev["ident"] == _ident(db)
    assert salt.hex() not in json.dumps(out) and salt.hex()[:8] not in json.dumps(out)
    assert hmac.compare_digest(bytes.fromhex(ev["mac"]), hmac.new(bytes.fromhex(ev["bind_key"]), salt, hashlib.sha256).digest())
    monkeypatch.setattr(at_rest_state, "claim_with_evidence", lambda main=None: ("looks_encrypted", "header"))
    assert "db_evidence" not in uninstall._db_evidence(str(data)), "a header alone is never evidence"


# -- row 520 (R866 iii) ----------------------------------------------------------------------------------------------------
_SWAP = r"""
import os, shutil
_real = os.walk
def _walk(top, *a, **k):
    for root, dirs, names in _real(top, *a, **k):
        yield root, dirs, names
        if os.path.basename(root) == "sub" and not os.path.islink(root):   # after the listing, the folder becomes a link
            outside = os.environ["OO_T_OUTSIDE"]
            shutil.rmtree(root); os.symlink(outside, root)
os.walk = _walk
"""


@posix_only
def test_a_folder_swapped_for_a_link_mid_walk_is_never_entered(tmp_path, monkeypatch):
    from src.safety.uninstall import _WATCHER_SRC

    data = _data(tmp_path)
    (data / "sub").mkdir()
    (data / "sub" / "a.bin").write_bytes(b"a" * 100)
    (data / "sub" / "b.bin").write_bytes(b"b" * 100)
    outside = tmp_path / "operator"
    outside.mkdir()
    (outside / "a.bin").write_bytes(b"OP" * 50)
    (outside / "b.bin").write_bytes(b"OP" * 50)
    monkeypatch.setenv("OO_T_OUTSIDE", str(outside))
    # the swap happens as soon as the walk has listed sub: its files are then reached through the link by path
    prelude = _SWAP.replace("yield root, dirs, names\n        if", "if").replace(
        "shutil.rmtree(root); os.symlink(outside, root)", "shutil.rmtree(root); os.symlink(outside, root)\n        yield root, dirs, names")
    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait()
    plan = {"wipe_data_dir": str(data), "audit_log": str(tmp_path / "audit.log")}
    subprocess.run([sys.executable, watcher_file(prelude + _WATCHER_SRC), str(dead.pid)], input=(json.dumps(plan) + "\n").encode("ascii"), timeout=120, check=True,
                   env={**os.environ, "HOME": str(tmp_path)})
    text = (tmp_path / "audit.log").read_text(encoding="utf-8")
    assert (outside / "a.bin").read_bytes() == b"OP" * 50 and (outside / "b.bin").read_bytes() == b"OP" * 50, "never written"
    assert "a folder on the way had become a link" in text and "THE ERASE MAY BE INCOMPLETE" in text, text



def test_a_plan_in_the_command_line_is_never_taken(tmp_path):
    """Rows 519/587: a plan (evidence included) in the command line is ignored; with nothing on stdin the watcher removes nothing
    and writes no log."""
    from src.safety.uninstall import _WATCHER_SRC

    data = _data(tmp_path)
    db = data / "open_omniscience.db"
    db.write_bytes(os.urandom(16) + b"E" * 8176)
    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait()
    plan = {"wipe_data_dir": str(data), "main_db_name": db.name, "db_evidence": _ev(db), "audit_log": str(tmp_path / "audit.log")}
    for stdin in (subprocess.DEVNULL, b"not json\n", b"[1, 2]\n"):
        kw = {"stdin": stdin} if stdin is subprocess.DEVNULL else {"input": stdin}
        subprocess.run([sys.executable, watcher_file(_WATCHER_SRC), str(dead.pid), json.dumps(plan)], timeout=120, check=True,
                       env={**os.environ, "HOME": str(tmp_path)}, **kw)
        assert db.exists() and data.exists() and not (tmp_path / "audit.log").exists(), stdin


def test_evidence_that_is_not_a_mapping_is_no_evidence(tmp_path):
    """Row 519: evidence in a shape the watcher cannot read is dropped, and the log says the encryption was not determined."""
    data = _data(tmp_path)
    db = data / "open_omniscience.db"
    db.write_bytes(os.urandom(16) + b"E" * 8176)
    text = _watch(tmp_path, {"wipe_data_dir": str(data), "main_db_name": db.name, "db_evidence": "not a mapping"})
    assert "salt pages destroyed" not in text and "encryption could not be determined" in text, text


def test_the_watcher_command_line_holds_neither_the_key_nor_the_mac(monkeypatch, fake_watcher_spawn):
    from src.safety import uninstall

    key, mac = "ab" * 32, "cd" * 32
    monkeypatch.setattr(uninstall, "_db_evidence", lambda wd: {"main_db_name": "open_omniscience.db",
                                                               "db_evidence": {"ident": [1, 2], "bind_key": key, "mac": mac}})
    seen: dict = {}

    class _In:
        def __init__(self): self.buf = b""
        def write(self, b): self.buf += b
        def flush(self): pass
        def close(self): seen["closed"] = True

    class _Proc:
        def __init__(self, argv, **kw):
            seen["argv"], seen["kw"] = argv, kw
            self.stdin = _In()
            seen["stdin"] = self.stdin

    monkeypatch.setattr(uninstall.subprocess, "Popen", _Proc)
    data = os.path.abspath("/x/data")  # a full path on Windows too, where one without a drive is refused (row 1391)
    plan = {"launchers": [], "venv": None, "app_folder": None, "wipe_data_dir": data, "wipe_store_dir": None,
            "passes": None, "data_scope": None, "audit_log": None}
    uninstall._default_spawn(plan, 12345)
    argv = " ".join(seen["argv"])
    assert key not in argv and mac not in argv, "never in the command line"
    assert seen["kw"]["stdin"] is uninstall.subprocess.PIPE and seen.get("closed")
    sent = json.loads(seen["stdin"].buf.split(b"\n")[0])
    assert sent["db_evidence"]["bind_key"] == key and sent["db_evidence"]["mac"] == mac
    assert sent["wipe_data_dir"] == data and seen["argv"][-1] == "12345", "the plan rides on stdin, the pid last in argv"


@posix_only
def test_a_data_folder_that_is_a_link_is_still_walked_by_handle(tmp_path):
    """Security reads of row 520: a data folder set up as a link to another place is resolved once, never a silent path walk."""
    real = tmp_path / "real-data"
    real.mkdir()
    (real / "sub").mkdir()
    (real / "sub" / "a.bin").write_bytes(b"a" * 100)
    link = tmp_path / "oo-data"
    os.symlink(real, link)
    text = _watch(tmp_path, {"wipe_data_dir": str(link)})
    assert not (real / "sub" / "a.bin").exists(), text
    assert "could not be held open" not in text and "had become a link" not in text, text


_OLD_RMTREE = """
import shutil as _sh
_r = _sh.rmtree
def _rt(path, ignore_errors=False, onerror=None):   # an rmtree with no dir_fd, as before Python 3.11
    return _r(path, ignore_errors=ignore_errors, onerror=onerror)
_rt.avoids_symlink_attacks = True
_sh.rmtree = _rt
"""
_NO_HANDLES = """
import os as _os
_os.supports_dir_fd.discard(_os.unlink)   # a system without folder handles (Windows): the walk goes by path
"""


def test_a_walk_by_path_is_said_never_assumed(tmp_path):
    """Security reads of row 520: where the folder handles cannot be used, the log says the wipe went by path."""
    data = _data(tmp_path)
    (data / "sub").mkdir()
    (data / "sub" / "a.bin").write_bytes(b"a" * 100)
    text = _watch(tmp_path, {"wipe_data_dir": str(data)}, prelude=_NO_HANDLES)
    assert not (data / "sub" / "a.bin").exists(), text
    assert "went by path, not by folder handle" in text, text


def test_an_rmtree_without_dir_fd_still_walks_by_handle(tmp_path):
    """The coordinator's carry-over from row 524: Python 3.9 and 3.10 (the system Python of macOS and Ubuntu 22.04) have no
    rmtree dir_fd; the walk never needed it, so it goes by handle there and never says it went by path."""
    data = _data(tmp_path)
    (data / "sub").mkdir()
    (data / "sub" / "a.bin").write_bytes(b"a" * 100)
    text = _watch(tmp_path, {"wipe_data_dir": str(data)}, prelude=_OLD_RMTREE)
    assert not data.exists(), text
    if os.name == "posix":
        assert "went by path" not in text, text


def test_a_handle_walk_never_says_it_went_by_path(tmp_path):
    data = _data(tmp_path)
    (data / "a.bin").write_bytes(b"a" * 100)
    text = _watch(tmp_path, {"wipe_data_dir": str(data)})
    if os.name == "posix":
        assert "went by path" not in text, text


_STUCK_UNLINK = """
import os as _os
_u = _os.unlink
def _unlink(p, *a, **k):   # the store's database name cannot be removed (a held file, a read-only folder)
    if str(p).endswith("analytics.duckdb"): raise PermissionError(13, "held")
    return _u(p, *a, **k)
_os.unlink = _unlink
_os.remove = _unlink
"""


def test_a_store_file_whose_name_could_not_be_removed_is_never_wiped(tmp_path):
    data = _data(tmp_path)
    store = tmp_path / "store"
    store.mkdir()
    (store / "analytics.duckdb").write_bytes(b"D" * 8192)
    text = _watch(tmp_path, {"wipe_data_dir": str(data), "wipe_store_dir": str(store)}, prelude=_STUCK_UNLINK)
    assert (store / "analytics.duckdb").exists()
    assert "wiped columnar store" not in text and "MAY BE INCOMPLETE" in text, text

