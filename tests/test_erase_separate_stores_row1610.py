"""
Row 1610 (R1230): a database kept apart from the library (the custody log, a Wikipedia, law, maps or medical file) that was NOT
encrypted has no key to destroy, so the panic erase overwrites it in full, not only its first page, and the report names each such
store with what became of it. It is never counted under "headers_destroyed", and the crypto-erase guarantee is not said beside it.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
from pathlib import Path

import pytest

from src.database.connect import have_driver
from src.safety import crypto_erase
from tests.test_erase_encryption_state_r819 import (  # noqa: F401 - the fixture is autouse
    _encrypted_db,
    _forget_evidence,
    _ident,
    _no_evidence_from_other_tests,
    _record,
)
from tests.test_erase_r865_rows515_517 import _ev, _watch

MARK = b"ROW-1610-WITNESS-" * 64
GUARANTEE = "permanently unrecoverable"
WHOLE = crypto_erase.plaintext_body_rewrite_supported()
#: Windows (row 594): with no handle open on the library, whether it was encrypted "could not be determined", and it is not named as destroyed.
LIBRARY, LIBRARY_HEAD = ("encrypted", ["open_omniscience.db"]) if WHOLE else ("unknown", [])
sqlcipher_only = pytest.mark.skipif(not have_driver(), reason="sqlcipher3 not installed")
posix_only = pytest.mark.skipif(not WHOLE, reason="the kept-handle rewrite is POSIX only")
node_only = pytest.mark.skipif(not shutil.which("node"), reason="node is not installed")
ROOT = Path(__file__).resolve().parents[1]


def _plain(path: Path, rows: int = 60) -> None:
    con = sqlite3.connect(path)
    con.execute("create table t(x blob)")
    con.executemany("insert into t values (?)", [(MARK,)] * rows)
    con.commit()
    con.close()
    assert MARK[:34] in path.read_bytes()[8192:], "the text is past the first page"


def _seed(tmp_path: Path, *, main: str = "encrypted") -> Path:
    """A data folder: the library, a plaintext wiki.db and custody_log.db; each of these has another name outside, to read it after."""
    data = tmp_path / "OOS data"
    data.mkdir()
    db = data / "open_omniscience.db"
    if main == "encrypted":
        _encrypted_db(db)
        _record(data, _ident(db))
        _forget_evidence()
    else:
        _plain(db)
    for name in ("wiki.db", "custody_log.db"):
        _plain(data / name)
        os.link(data / name, tmp_path / ("other-" + name))
    return data


def _erase(data: Path) -> dict:
    return crypto_erase.quick_crypto_erase(confirm=True, data_dir=data)


def _by_name(rep: dict) -> dict:
    return {st["store"]: st for st in rep["separate_stores"]}


@sqlcipher_only
def test_plaintext_side_stores_are_overwritten_in_full_beside_an_encrypted_library(tmp_path):
    data = _seed(tmp_path)
    size = (tmp_path / "other-wiki.db").stat().st_size
    rep = _erase(data)
    assert rep["corpus_encryption"] == LIBRARY, rep
    for name in ("wiki.db", "custody_log.db"):
        after = (tmp_path / ("other-" + name)).read_bytes()
        assert MARK[:17] not in after, name
        assert _by_name(rep)[name] == {"store": name, "state": "overwritten", "reason": None, "other_names": 1, "deleted": True,
                                       "touched": True, "form": "plain"}
    assert (tmp_path / "other-wiki.db").stat().st_size == size, "rewritten in place, never cut"
    assert rep["headers_destroyed"] == LIBRARY_HEAD, "a store that was not encrypted had no key page to destroy"
    assert not data.exists()
    # the library's guarantee is not said beside databases that had no key
    assert GUARANTEE not in rep["limit"] and "were not shown to be encrypted" in rep["limit"], rep["limit"]
    words = crypto_erase.separate_store_sentences(rep)
    assert any(w.startswith("wiki.db: this database was not encrypted. It was overwritten in full.") for w in words), words
    assert words[-1] == crypto_erase.SEPARATE_STORES_REST and not any("crypto-erase" in w for w in words)


def test_with_an_unencrypted_library_all_three_are_overwritten_in_full(tmp_path):
    data = _seed(tmp_path, main="plain")
    os.link(data / "open_omniscience.db", tmp_path / "other-main.db")
    rep = _erase(data)
    assert rep["headers_destroyed"] == [] and set(_by_name(rep)) == {"wiki.db", "custody_log.db"}
    assert {st["state"] for st in rep["separate_stores"]} == {"overwritten"}, rep["separate_stores"]
    for name in ("other-wiki.db", "other-custody_log.db") + (("other-main.db",) if WHOLE else ()):
        assert MARK[:17] not in (tmp_path / name).read_bytes(), name


@sqlcipher_only
def test_an_encrypted_side_store_stays_a_key_page_erase_and_is_not_listed(tmp_path):
    data = tmp_path / "OOS data"
    data.mkdir()
    db = data / "open_omniscience.db"
    _encrypted_db(db)
    _record(data, _ident(db))
    _encrypted_db(data / "wiki.db")
    _forget_evidence()
    os.link(data / "wiki.db", tmp_path / "other-wiki.db")
    body = (data / "wiki.db").read_bytes()[4096:]
    rep = _erase(data)
    assert rep["separate_stores"] == [] and sorted(rep["headers_destroyed"]) == [*LIBRARY_HEAD, "wiki.db"]
    after = (tmp_path / "other-wiki.db").read_bytes()
    assert after[4096:] == body, "the encrypted body is never rewritten"
    assert "were not shown to be encrypted" not in rep["limit"]
    assert crypto_erase.separate_store_sentences(rep) == []


@sqlcipher_only
def test_a_store_with_a_destroyed_header_and_a_readable_body_is_overwritten_in_full(tmp_path):
    """An erase cut short may have left only the first page as noise: the header then says nothing, the body does."""
    data = _seed(tmp_path)
    with open(data / "wiki.db", "r+b") as f:
        f.write(os.urandom(4096))
    rep = _erase(data)
    st = _by_name(rep)["wiki.db"]
    assert st["form"] == "unknown" and st["state"] == "overwritten" and st["deleted"] is True, st
    assert "wiki.db" not in rep["headers_destroyed"]
    assert MARK[:17] not in (tmp_path / "other-wiki.db").read_bytes()
    assert any(w.startswith("wiki.db: this database could not be confirmed as encrypted.") for w in crypto_erase.separate_store_sentences(rep))


@posix_only
@sqlcipher_only
def test_the_keys_go_before_any_whole_overwrite(tmp_path, monkeypatch):
    data = _seed(tmp_path)
    keys = data / "keys"
    keys.mkdir()
    (keys / "custody_ed25519.pem").write_bytes(b"k" * 200)
    seen = []
    real = crypto_erase._rewrite_plain

    def spy(rec, **kw):
        seen.append((keys.exists(), (data / "wiki.db").exists()))
        return real(rec, **kw)

    monkeypatch.setattr(crypto_erase, "_rewrite_plain", spy)
    _erase(data)
    assert seen == [(False, False)] * 2, "the keys are gone and the names deleted before the long part begins"


@posix_only
@sqlcipher_only
def test_a_stop_keeps_what_was_done_and_says_the_rest(tmp_path, monkeypatch):
    data = _seed(tmp_path)
    real, calls = crypto_erase._rewrite_plain, []

    def stop_second(rec, **kw):
        calls.append(1)
        if len(calls) == 2:
            raise KeyboardInterrupt
        return real(rec, **kw)

    monkeypatch.setattr(crypto_erase, "_rewrite_plain", stop_second)
    rep = _erase(data)
    states = [(st["state"], st["reason"]) for st in rep["separate_stores"]]
    assert states == [("overwritten", None), ("first_page", "stopped")], states
    assert not data.exists()
    lines = crypto_erase.separate_store_sentences(rep)
    assert "Its first page was overwritten. The rest was not overwritten. The overwrite was stopped before it finished." in lines[1], lines


@posix_only
def test_a_stop_during_the_library_leaves_the_others_and_says_so(tmp_path, monkeypatch):
    data = _seed(tmp_path, main="plain")
    real = crypto_erase._finish_main_rewrite

    def stopped(report, generation, own_open, **kw):
        real(report, generation, own_open, **kw)
        report["plaintext_store"]["reason"] = "stopped"

    monkeypatch.setattr(crypto_erase, "_finish_main_rewrite", stopped)
    rep = _erase(data)
    assert {(st["state"], st["reason"]) for st in rep["separate_stores"]} == {("first_page", "stopped")}, rep["separate_stores"]


@posix_only
@sqlcipher_only
def test_a_failed_write_is_named_and_never_said_as_whole(tmp_path, monkeypatch):
    data = _seed(tmp_path)
    monkeypatch.setattr(crypto_erase, "_rewrite_plain", lambda rec, **kw: (_ for _ in ()).throw(OSError("no")))
    rep = _erase(data)
    assert {(st["state"], st["reason"]) for st in rep["separate_stores"]} == {("not_overwritten", "write_failed")}


@posix_only
@sqlcipher_only
def test_the_command_line_says_once_that_the_overwrite_runs(tmp_path, monkeypatch):
    said = []
    monkeypatch.setattr(crypto_erase, "plain_rewrite_notice", lambda: said.append(crypto_erase.plain_notice_now))
    _erase(_seed(tmp_path))
    assert said == [crypto_erase.SEPARATE_STORES_NOTICE]


@sqlcipher_only
def test_the_scrub_after_it_never_claims_the_guarantee(tmp_path):
    _erase(_seed(tmp_path))
    assert crypto_erase._LAST_ERASE_ENCRYPTED is (True if WHOLE else None) and crypto_erase._LAST_ERASE_SEPARATE is True


@sqlcipher_only
def test_the_way_without_kept_handles_overwrites_in_full_too(tmp_path, monkeypatch):
    """Windows cannot unlink an open file: there each store keeps its name until it is overwritten in full by it."""
    monkeypatch.setattr(crypto_erase, "plaintext_body_rewrite_supported", lambda: False)
    data = _seed(tmp_path)
    with open(data / "wiki.db", "r+b") as f:
        f.write(os.urandom(4096))
    rep = _erase(data)
    got = {n: (st["form"], st["state"], st["deleted"]) for n, st in _by_name(rep).items()}
    assert got == {"wiki.db": ("unknown", "overwritten", True), "custody_log.db": ("plain", "overwritten", True)}, got
    assert not {"wiki.db", "custody_log.db"} & set(rep["headers_destroyed"]) and not (data / "wiki.db").exists()
    for name in ("wiki.db", "custody_log.db"):
        assert MARK[:17] not in (tmp_path / ("other-" + name)).read_bytes(), name


@posix_only
@sqlcipher_only
def test_a_store_that_cannot_be_opened_for_writing_is_deleted_and_its_log_overwritten(tmp_path, monkeypatch):
    """A read-only file kept elsewhere through a link: it goes, its log is overwritten, and its line says what was done."""
    data = _seed(tmp_path)
    away = tmp_path / "away"
    away.mkdir()
    os.replace(data / "wiki.db", away / "wiki.db")
    os.symlink(away / "wiki.db", data / "wiki.db")
    (away / "wiki.db-wal").write_bytes(MARK * 200)
    os.link(away / "wiki.db", tmp_path / "third")
    real = crypto_erase._open_and_unlink_plain_at
    monkeypatch.setattr(crypto_erase, "_open_and_unlink_plain_at",
                        lambda db, *a, **k: crypto_erase._untouched("unidentified") if db.name == "wiki.db" else real(db, *a, **k))
    with open(away / "wiki.db-wal", "rb") as log:
        st = _by_name(_erase(data))["wiki.db"]
        assert MARK[:17] not in log.read()
    assert (st["form"], st["state"], st["reason"], st["touched"], st["deleted"]) == ("plain", "not_overwritten", "write_failed", True, True), st
    assert st["other_names"] >= 1 and list(away.iterdir()) == []


@posix_only
@sqlcipher_only
def test_a_stop_ends_the_overwrites_even_after_an_earlier_fault(tmp_path, monkeypatch):
    calls = []

    def rewrite(fd, **kw):
        calls.append(fd)
        raise KeyboardInterrupt

    data = _seed(tmp_path)
    monkeypatch.setattr(crypto_erase, "_rewrite_fd", rewrite)
    real = crypto_erase._open_and_unlink_plain_at

    def fault(db, *a, **k):
        rec = real(db, *a, **k)
        rec["reason"] = "changed"
        return rec

    monkeypatch.setattr(crypto_erase, "_open_and_unlink_plain_at", fault)
    assert {st["reason"] for st in _erase(data)["separate_stores"]} == {"stopped"} and len(calls) == 1


@posix_only
@sqlcipher_only
def test_the_library_s_key_page_is_written_again_while_the_long_overwrite_runs(tmp_path, monkeypatch):
    """A commit already under way may put the salt page back in the deleted library: it never waits for the other stores to be done."""
    data = _seed(tmp_path)
    late = os.open(data / "open_omniscience.db", os.O_RDWR)
    salt = b"SALT-PUT-BACK-BY-A-LATE-COMMIT!!" * 128
    monkeypatch.setattr(crypto_erase, "_MEANWHILE_S", 0.0)
    order = []
    settle, real = crypto_erase.settle_other_holders, crypto_erase._rewrite_plain

    def settled(generation, **kw):
        order.append("holders")
        return settle(generation, **kw)

    def rewrite(rec, *, may_write, between=None):
        order.append("body")

        def then():
            if len(order) == 2:
                order.append("commit")
                os.pwrite(late, salt, 0)
            between()
            if "gone" not in order and os.pread(late, 4096, 0) != salt:
                order.append("gone")

        return real(rec, may_write=may_write, between=then)

    monkeypatch.setattr(crypto_erase, "settle_other_holders", settled)
    monkeypatch.setattr(crypto_erase, "_rewrite_plain", rewrite)
    try:
        rep = _erase(data)
    finally:
        os.close(late)
    assert order[:4] == ["holders", "body", "commit", "gone"], order
    assert order[-1] == "holders", "and the check still follows the overwrite"
    assert {st["state"] for st in rep["separate_stores"]} == {"overwritten"}


@posix_only
@sqlcipher_only
def test_another_program_seen_before_the_long_overwrite_is_still_said_after_it(tmp_path, monkeypatch):
    answers = [crypto_erase.HOLDER_HELD, crypto_erase.HOLDER_NONE]
    monkeypatch.setattr(crypto_erase, "settle_other_holders", lambda generation, **kw: answers.pop(0))
    assert _erase(_seed(tmp_path))["other_holder"] == crypto_erase.HOLDER_HELD and answers == []


@posix_only
@sqlcipher_only
def test_an_open_connection_is_matched_by_the_app_s_own_name_for_a_linked_store(tmp_path, monkeypatch):
    from src.versioned import store as lane_store

    data = _seed(tmp_path)
    away = tmp_path / "away"
    away.mkdir()
    os.replace(data / "wiki.db", away / "mywiki.db")
    os.symlink(away / "mywiki.db", data / "wiki.db")
    monkeypatch.setattr(lane_store, "open_anywhere", lambda kind: 1)
    got = _by_name(_erase(data))
    assert got["mywiki.db"]["reason"] == "pool" and got["custody_log.db"]["reason"] is None, got
    assert not (away / "mywiki.db").exists()


@posix_only
@sqlcipher_only
@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="a folder's mode does not stop root")
def test_a_noise_header_store_that_could_not_be_deleted_is_said_as_there(tmp_path):
    data = _seed(tmp_path)
    away = tmp_path / "away"
    away.mkdir()
    os.replace(data / "wiki.db", away / "wiki.db")
    os.symlink(away / "wiki.db", data / "wiki.db")
    with open(away / "wiki.db", "r+b") as f:
        f.write(os.urandom(4096))
    away.chmod(0o500)
    try:
        st = _by_name(_erase(data))["wiki.db"]
    finally:
        away.chmod(0o700)
    assert st["state"] == "overwritten" and st["deleted"] is False, st


@sqlcipher_only
def test_without_kept_handles_a_store_that_vanishes_stops_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(crypto_erase, "plaintext_body_rewrite_supported", lambda: False)
    data = tmp_path / "OOS data"
    data.mkdir()
    _encrypted_db(data / "wiki.db")
    _encrypted_db(data / "osm.db")
    keys = data / "keys"
    keys.mkdir()
    (keys / "custody_ed25519.pem").write_bytes(b"k" * 200)
    _forget_evidence()
    real, seen = crypto_erase._pin_file, []

    def pin(p):
        got = real(p)
        if p.name == "wiki.db":
            seen.append(keys.exists() and any(keys.iterdir()))
            if len(seen) == 2:
                p.unlink()
        return got

    monkeypatch.setattr(crypto_erase, "_pin_file", pin)
    rep = _erase(data)
    assert seen == [True, False], "its body is looked at only once the keys are gone"
    assert "osm.db" in rep["headers_destroyed"] and not data.exists()


@sqlcipher_only
def test_without_kept_handles_a_store_no_write_reached_is_said_as_not_overwritten(tmp_path, monkeypatch):
    monkeypatch.setattr(crypto_erase, "plaintext_body_rewrite_supported", lambda: False)
    real = crypto_erase._overwrite
    monkeypatch.setattr(crypto_erase, "_overwrite", lambda p, **kw: False if Path(p).name == "wiki.db" else real(p, **kw))
    got = _by_name(_erase(_seed(tmp_path)))
    assert (got["wiki.db"]["state"], got["wiki.db"]["reason"]) == ("not_overwritten", "write_failed")
    assert got["custody_log.db"]["state"] == "overwritten"


@posix_only
@sqlcipher_only
def test_a_stop_outside_the_writes_ends_them_too_after_an_earlier_fault(tmp_path, monkeypatch):
    data = _seed(tmp_path, main="plain")
    real, calls = crypto_erase._open_and_unlink_plain_at, []

    def fault(db, *a, **k):
        rec = real(db, *a, **k)
        rec["reason"] = rec["reason"] or "changed"
        return rec

    def stop():
        calls.append(1)
        raise KeyboardInterrupt

    monkeypatch.setattr(crypto_erase, "_open_and_unlink_plain_at", fault)
    monkeypatch.setattr(crypto_erase, "plain_rewrite_notice", stop)
    rep = _erase(data)
    assert rep["plaintext_store"]["reason"] == "stopped" and calls == [1]
    assert {st["reason"] for st in rep["separate_stores"]} == {"stopped"}


@pytest.mark.parametrize("left,code", [({}, 0), ({"state": "partially_overwritten", "reason": "reserve"}, 3), ({"deleted": False}, 3)])
def test_the_command_line_s_exit_code_says_a_store_left_short(tmp_path, monkeypatch, capsys, left, code):
    from src.api import _panic_precheck, main
    from src.safety import data_scope, panic

    st = {"store": "wiki.db", "state": "overwritten", "reason": None, "other_names": 0, "deleted": True, "touched": True, "form": "plain"}
    rep = {"files_seen": 1, "files_wiped": 1, "removed": True, "encrypted_corpus": True, "corpus_encryption": "encrypted", "limit": "L", "data_dir": "D",
           "other_holder": "none", "scope": "data-folder", "separate_stores": [{**st, **left}]}
    monkeypatch.setenv("OO_DATA_DIR", str(tmp_path / "gone"))
    monkeypatch.setattr(main, "_main_db_file", lambda: None)  # never the library an earlier test left behind
    monkeypatch.setattr(_panic_precheck, "target_was_there", True)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setattr(crypto_erase, "plain_rewrite_notice", None)  # the command sets it: put back afterwards
    monkeypatch.setattr(panic, "panic_wipe", lambda **kw: rep)
    monkeypatch.setattr("src.safety.panic_wipe", lambda **kw: rep, raising=False)
    monkeypatch.setattr(main, "_library_elsewhere", lambda *a, **kw: ([], []))
    monkeypatch.setattr(data_scope, "stores_in", lambda folder: [])
    got = 0
    try:
        main._panic_cli(force=True)
    except SystemExit as exc:
        got = exc.code or 0
    out = capsys.readouterr().out
    assert got == code, out
    assert ("THE ERASE MAY BE INCOMPLETE: a database kept apart" in out) == (code == 3) and "wiki.db: this database was not encrypted." in out


# ---------------------------------------------------------------- the uninstall's log


@pytest.mark.parametrize("header_gone", [False, True])
def test_the_uninstall_overwrites_in_full_and_never_says_crypto_erase_alone(tmp_path, header_gone):
    data = tmp_path / "oo-data"
    data.mkdir()
    db = data / "open_omniscience.db"
    db.write_bytes(os.urandom(16) + b"E" * 8176)
    _plain(data / "custody_log.db")
    (data / "wiki.db").write_bytes(sealed := os.urandom(40960))
    if header_gone:
        with open(data / "custody_log.db", "r+b") as f:
            f.write(os.urandom(4096))
    # read back through handles opened before the erase: another name would make it another case (R839/R840)
    with open(data / "custody_log.db", "rb") as plain, open(data / "wiki.db", "rb") as keyed:
        if os.name == "nt":
            pytest.skip("an open file cannot be unlinked there")
        text = _watch(tmp_path, {"wipe_data_dir": str(data), "main_db_name": db.name, "db_evidence": _ev(db), "enc_names": ["wiki.db"]})
        assert MARK[:17] not in plain.read()
        after = keyed.read()
    assert after[4096:] == sealed[4096:] and after[:4096] != sealed[:4096], "an encrypted one loses its first page only"
    assert "1 other database(s) were not shown to be encrypted: overwritten in full, not crypto-erased" in text and not data.exists(), text


def test_the_uninstall_destroys_page_one_when_the_look_at_the_body_fails(tmp_path):
    """A read error part-way leaves the position elsewhere: page 1 is written all the same, with no descriptor kept (as on Windows)."""
    data = tmp_path / "oo-data"
    data.mkdir()
    db = data / "open_omniscience.db"
    db.write_bytes(os.urandom(8192))
    (data / "wiki.db").write_bytes(sealed := os.urandom(200 * 4096))
    prelude = ("import os\n_read = os.read\n"
               "def read(fd, n):\n"
               "    if n > 16 and os.fstat(fd).st_size == 819200 and os.lseek(fd, 0, os.SEEK_CUR) >= 8192: raise OSError(5, 'EIO')\n"
               "    return _read(fd, n)\nos.read = read\n")
    with open(data / "wiki.db", "rb") as f:
        if os.name == "nt":
            pytest.skip("an open file cannot be unlinked there")
        from src.safety import uninstall

        was = uninstall._WATCHER_SRC
        assert "MAX_KEPT = 64" in was
        uninstall._WATCHER_SRC = was.replace("MAX_KEPT = 64", "MAX_KEPT = 0")
        try:
            _watch(tmp_path, {"wipe_data_dir": str(data), "main_db_name": db.name, "db_evidence": _ev(db), "enc_names": ["wiki.db"]}, prelude)
        finally:
            uninstall._WATCHER_SRC = was
        after = f.read()
    assert after[:4096] != sealed[:4096], "its salt page"
    assert after[4096:] == sealed[4096:]


# ---------------------------------------------------------------- the two pages


_SEPARATE = [
    {"store": "wiki.db", "state": "overwritten", "reason": None, "other_names": 0, "deleted": True, "touched": True, "form": "plain"},
    {"store": "law.db", "state": "first_page", "reason": "stopped", "other_names": 0, "deleted": True, "touched": True, "form": "unknown"},
]


@node_only
def test_the_lock_screen_names_each_store_and_is_not_clean():
    from tests.test_wipe_while_locked_row1034 import _CLEAN, _lines_for

    lines = _lines_for({**_CLEAN, "separate_stores": _SEPARATE})
    text = "\n".join(lines).replace("\u2066", "").replace("\u2069", "")
    assert "wiki.db: this database was not encrypted. It was overwritten in full. It was deleted." in text
    assert ("law.db: this database could not be confirmed as encrypted. Its first page was overwritten. The rest was not overwritten. "
            "The overwrite was stopped before it finished. It was deleted.") in text
    assert lines[0] == "erase may be incomplete" and GUARANTEE not in text


def test_every_sentence_ships_in_every_locale_and_both_pages_say_that_it_runs():
    running = ("The erase is running. It can take several minutes when a database is not encrypted. Closing this page does not stop it, "
               "and the app closes only when the erase has finished.")
    words = [*crypto_erase.SEPARATE_STORE_FORM.values(), *crypto_erase.SEPARATE_STORE_STATE.values(), crypto_erase.SEPARATE_STORES_REST, running]
    pages = [(ROOT / "src/static" / f).read_text(encoding="utf-8") for f in ("unlock.js", "app-backup.js")]
    for w in words:
        assert all(w in p for p in pages), w
        for f in sorted((ROOT / "src/static/locales").glob("*.json")):
            got = json.loads(f.read_text(encoding="utf-8")).get(w)
            assert got and ("{store}" in got) == ("{store}" in w), (f.name, w)
