"""Row 1642: an unencrypted library left in the data folder after ``DATABASE_URL`` moved the library is named, and the status never says
complete beside it. A panic wipe and a secure uninstall overwrite it whole before its name goes."""

from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from src.api import unlock as unlock_mod
from src.database import at_rest_state
from src.database import connect as connect_mod
from src.safety import leftovers
from tests.test_stores_where_the_app_opens_them_row1619 import KEY as PASSPHRASE
from tests.test_stores_where_the_app_opens_them_row1619 import (  # noqa: F401 - fixtures
    STAMP,
    _clean_gate,
    _sqlite,
    encrypted_once,
    home,
    plain,
)
from tests.test_uninstall_library_elsewhere_row1499 import WORDS, _uninstall, place, posix_only  # noqa: F401 - fixture

ROOT = Path(__file__).resolve().parents[1]
KEY = "correct horse battery"


def _library(at: Path) -> Path:
    c = sqlite3.connect(at)
    c.execute("CREATE TABLE t (x)")
    c.executemany("INSERT INTO t VALUES (?)", [(WORDS.decode() + str(i),) for i in range(2000)])
    c.commit()
    c.close()
    return at


def test_it_is_named_with_its_place_size_and_date_and_the_status_is_not_complete(home):  # noqa: F811
    data, _main, _held = home
    assert at_rest_state.status()["complete"] is True
    old = _library(data / "open_omniscience.db")
    os.utime(old, (1_700_000_000, 1_700_000_000))
    st = at_rest_state.status()
    assert st["old_library"] == {"path": str(old), "bytes": old.stat().st_size, "changed_at": "2023-11-14T22:13:20+00:00"}
    assert st["complete"] is False and st["pending"] == []  # nothing here would encrypt it at the next unlock
    assert unlock_mod.doctor()["at_rest"]["old_library"] == st["old_library"]
    assert at_rest_state.finish_pending("long passphrase of nobody") == {"finished": [], "still_pending": []}
    assert WORDS in old.read_bytes()


def test_every_store_is_still_said_encrypted_beside_it_and_not_when_one_is_not(home):  # noqa: F811
    data, _main, _held = home
    _library(data / "open_omniscience.db")
    assert at_rest_state.status()["stores_encrypted"] is True  # what the page confirms after an encryption
    (data / "wiki.db").unlink()
    _sqlite(data / "wiki.db")
    assert at_rest_state.status()["stores_encrypted"] is False


def test_copies_of_it_in_the_data_folder_are_listed_and_never_offered_for_erasing(home):  # noqa: F811
    data, _main, _held = home
    names = [f"pre-encrypt-{STAMP}-open_omniscience.db", f"open_omniscience.damaged-{STAMP}.db", f"open_omniscience.pre-rebuild-{STAMP}.db"]
    for n in names:
        _library(data / n)
    listed = {f["name"]: f for f in leftovers.find()["files"]}
    assert set(names) <= set(listed)
    for n in names:
        f = listed[n]
        assert f["why"] == leftovers.STORE_NOT_OPEN and not f["store"]
        assert leftovers.erase(f["place"], n, f["id"], lambda: [])["removed"] is False and (data / n).exists()


def test_an_unfinished_encryption_of_it_never_stands_for_the_librarys_own_of_the_same_name(home, monkeypatch):  # noqa: F811
    data, main, _held = home
    named = main.with_name("open_omniscience.db")
    main.rename(named)
    monkeypatch.setattr(unlock_mod, "main_db_path", lambda **_kw: named)
    at_rest_state._probed.clear()
    assert at_rest_state.prove_corpus(PASSPHRASE)
    name = f"open_omniscience.db.enc-{STAMP}"
    for folder in (data, named.parent):
        _library(folder / name)
        os.utime(folder / name, (1_700_000_000, 1_700_000_000))
    rows = {f["place"]: f for f in leftovers.find()["files"] if f["name"] == name}
    f = rows["data"]
    assert f["erase"] is False and f["why"] == leftovers.NOT_RECORDED
    assert leftovers.erase("data", name, f["id"], lambda: [])["removed"] is False
    assert (data / name).exists() and (named.parent / name).exists()


def test_the_command_says_it(home, monkeypatch, capsys):  # noqa: F811
    import scripts.encrypt_db as command

    data, main, _held = home
    monkeypatch.setattr(connect_mod, "get_passphrase", lambda: None)  # a program of its own: no key
    for n in ("custody_log.db", "anchors.db"):
        at_rest_state.record_encrypted("custody" if n.startswith("custody") else "anchors")
    old = _library(data / "open_omniscience.db")
    st = at_rest_state.status()
    monkeypatch.setattr(at_rest_state, "claim_for", lambda _p: "encrypted")
    monkeypatch.setattr(at_rest_state, "status", lambda _p=None: {**st, "stores_encrypted": True})
    assert command.main() == 1
    said = capsys.readouterr().out
    assert str(old) in said and f"{main.name} and the app's other stores are encrypted" in said and "not shown encrypted" not in said


def test_its_log_counts_in_its_size(home):  # noqa: F811
    data, _main, _held = home
    old = _library(data / "open_omniscience.db")
    (data / "open_omniscience.db-wal").write_bytes(b"x" * 100)
    assert at_rest_state.old_library()["bytes"] == old.stat().st_size + 100


def test_the_library_itself_and_what_is_not_an_unencrypted_database_are_never_named(home, monkeypatch):  # noqa: F811
    data, main, _held = home
    at = data / "open_omniscience.db"
    assert at_rest_state.old_library() is None
    at.write_bytes(main.read_bytes())  # encrypted
    assert at_rest_state.old_library() is None
    at.unlink()
    at.mkdir()
    assert at_rest_state.old_library() is None
    at.rmdir()
    _library(at)
    assert at_rest_state.old_library() is not None
    monkeypatch.setattr(unlock_mod, "main_db_path", lambda **_kw: at)  # the default place: the app's own library
    assert at_rest_state.old_library() is None


def test_a_link_in_the_data_folder_to_the_library_is_the_library(plain):  # noqa: F811
    data, main, _held = plain
    try:
        (data / "open_omniscience.db").symlink_to(main)
    except OSError:
        pytest.skip("links cannot be made here")
    assert at_rest_state.old_library() is None


@posix_only
def test_a_secure_uninstall_that_wipes_the_data_overwrites_it_whole(place):  # noqa: F811
    pytest.importorskip("sqlcipher3")
    top, app, data = place
    old = _library(data / "open_omniscience.db")
    lib = top / "elsewhere" / "library.db"
    lib.touch()
    with old.open("rb") as held:
        _res, text = _uninstall(top, app, lib, key=KEY, tick=lib)
        left = held.read()
    assert not old.exists(), text
    assert left and WORDS not in left, text


_WIPE = """
import sys
from src.safety import crypto_erase
assert crypto_erase.quick_crypto_erase(confirm=True)["corpus_encryption"] is not None
"""


@posix_only
def test_a_panic_wipe_overwrites_it_whole(place):  # noqa: F811
    top, _app, data = place
    old = _library(data / "open_omniscience.db")
    env = {k: v for k, v in os.environ.items() if not k.startswith(("OO_", "XDG_", "DATABASE_"))}
    env |= {"HOME": str(top / "home"), "PYTHONPATH": str(ROOT), "OO_DATA_DIR": str(data), "OO_AUDIT_DIR": str(top / "audit"),
            "OO_AUDIT_EARLIER_DIR": str(top / "audit-earlier"), "OO_DB_PLAINTEXT": "1",
            "DATABASE_URL": f"sqlite:///{_sqlite(top / 'elsewhere' / 'library.db')}"}
    with old.open("rb") as held:
        got = subprocess.run([sys.executable, "-c", _WIPE], cwd=top, env=env, capture_output=True, text=True, timeout=120)
        left = held.read()
    assert got.returncode == 0, got.stderr[-2000:]
    assert not old.exists()
    assert left and WORDS not in left
