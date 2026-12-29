"""R828: the at-rest record keeps a MAC, never page 1's bytes (1); the erase overwrites and unlinks it in its key-material pass,
before any bulk work, and says "key material may remain" when it cannot (2); it is excluded from every backup, export,
field-data file and diagnostic bundle (3); an entry goes when its file is erased, replaced or decrypted (4)."""
from __future__ import annotations

import contextlib
import json
import os
from pathlib import Path

import pytest

from src.database import at_rest_state
from src.database import connect as connect_module
from src.database.connect import connect, have_driver, read_at
from src.safety import crypto_erase
from tests.os_scope import scope_os

_PW = "row-400-r828-test-passphrase"

posix_only = pytest.mark.skipif(not crypto_erase.plaintext_body_rewrite_supported(), reason="the R817 path is POSIX only")
sqlcipher_only = pytest.mark.skipif(not have_driver(), reason="sqlcipher3 not installed")
# a kept handle reading a file after its unlink, a FIFO, a symlink: POSIX file semantics (Opus read of 0da0c37de)
posix_fs = pytest.mark.skipif(os.name != "posix", reason="POSIX file semantics")
_ROOT = Path(__file__).resolve().parent.parent


def _encrypted_db(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    con = connect(path, key=_PW, create_encrypted=True)
    con.execute("CREATE TABLE t(x)")
    con.executemany("INSERT INTO t VALUES (?)", [("row" * 50,)] * 200)
    con.commit()
    con.close()


def _ident(p: Path) -> tuple[int, int]:
    st = os.stat(p)
    return (st.st_dev, st.st_ino)


def _record(main: Path) -> Path:
    key = os.urandom(32)
    entry = {"encrypted_at": "2026-11-24T00:00:00Z", "read_back_with_key": True, "dev": _ident(main)[0], "ino": _ident(main)[1],
             "mac": at_rest_state._mac(key, main.read_bytes()[:16])}
    p = main.parent / at_rest_state.RECORD_NAME
    p.write_text(json.dumps({"version": 1, "binding_key": key.hex(), "stores": {"corpus": entry}}), encoding="utf-8")
    return p


class _Kept:
    """A read handle on a file, kept open across the erase: it sees the bytes written over the file in place."""

    def __init__(self, path: Path) -> None:
        self.fd = os.open(path, os.O_RDONLY | getattr(os, "O_BINARY", 0))

    def read(self) -> bytes:
        return read_at(self.fd, os.fstat(self.fd).st_size, 0)

    def __del__(self) -> None:
        with contextlib.suppress(OSError):
            os.close(self.fd)


def _forget_evidence() -> None:
    with connect_module._lock:
        connect_module._opened_with_key.clear()
        connect_module._opened_plain.clear()


# ---------------------------------------------------------------- (1) a MAC, never the bytes


def test_the_mac_needs_the_bytes_and_never_holds_them():
    key, head = os.urandom(32), os.urandom(16)
    mac = at_rest_state._mac(key, head)
    assert len(bytes.fromhex(mac)) == 32 and head.hex() not in mac
    assert mac == at_rest_state._mac(key, head) and mac != at_rest_state._mac(os.urandom(32), head)
    assert mac != at_rest_state._mac(key, os.urandom(16))


@sqlcipher_only
def test_a_keyed_open_writes_no_byte_of_page_one(tmp_path):
    db = tmp_path / "open_omniscience.db"
    _encrypted_db(db)
    connect(db, key=_PW).close()
    at_rest_state.note_main_open(db)
    raw = (tmp_path / at_rest_state.RECORD_NAME).read_text(encoding="utf-8")
    doc = json.loads(raw)
    page1 = db.read_bytes()[:4096]
    rec_bytes = (tmp_path / at_rest_state.RECORD_NAME).read_bytes()
    assert page1[:16].hex() not in raw.lower() and page1[:16] not in rec_bytes, "neither the salt as hex nor as raw bytes"
    for start in range(0, 16):  # not the salt, nor any 4-byte run of it, in any case
        assert page1[start:start + 4].hex() not in raw.lower()
        assert page1[start:start + 4] not in rec_bytes
    entry = doc["stores"]["corpus"]
    assert set(entry) == {"encrypted_at", "read_back_with_key", "dev", "ino", "mac"} and "head" not in entry
    assert at_rest_state.record_names_identity(raw.encode(), _ident(db), page1[:16])


# ---------------------------------------------------------------- (2) the erase's key-material pass


@posix_fs
def test_the_record_is_overwritten_before_it_is_unlinked(tmp_path):
    folder = tmp_path / "f"
    folder.mkdir()
    rec = folder / at_rest_state.RECORD_NAME
    before = b'{"version": 1, "binding_key": "' + os.urandom(32).hex().encode() + b'", "stores": {}}'
    rec.write_bytes(before)
    kept = _Kept(rec)  # an open handle sees what was written over the name (a second NAME would make the erase refuse it)
    raw, outcome = crypto_erase._take_record(folder)
    assert raw == before and outcome == "destroyed"
    assert not rec.exists() and kept.read() != before and len(kept.read()) == len(before)


def test_a_record_that_cannot_be_overwritten_is_left_never_destroyed(tmp_path, monkeypatch):
    folder = tmp_path / "f"
    folder.mkdir()
    rec = folder / at_rest_state.RECORD_NAME
    rec.write_bytes(b"{}")
    real_open = os.open

    def refuse(path, flags, *a, **k):
        if str(path).endswith(at_rest_state.RECORD_NAME) and flags & os.O_RDWR:
            raise PermissionError("read-only")
        return real_open(path, flags, *a, **k)

    scope_os(monkeypatch, crypto_erase, open=refuse)
    assert crypto_erase._take_record(folder)[1] == "left"
    assert not rec.exists(), "still unlinked when its name holds the same file (Opus read, row 400), and said as left"


def test_a_record_that_cannot_be_unlinked_is_left_never_destroyed(tmp_path, monkeypatch):
    folder = tmp_path / "f"
    folder.mkdir()
    rec = folder / at_rest_state.RECORD_NAME
    rec.write_bytes(b'{"stores": {}}')
    real_unlink = os.unlink

    def refuse(path, *a, **k):
        if str(path).endswith(at_rest_state.RECORD_NAME):
            raise PermissionError("busy")
        return real_unlink(path, *a, **k)

    scope_os(monkeypatch, crypto_erase, unlink=refuse)
    raw, outcome = crypto_erase._take_record(folder)
    assert outcome == "left" and raw == b'{"stores": {}}'
    assert rec.read_bytes() != b'{"stores": {}}', "overwritten all the same"


@posix_fs
def test_a_link_at_the_record_s_name_is_never_written(tmp_path):
    folder = tmp_path / "f"
    folder.mkdir()
    target = tmp_path / "elsewhere.json"
    target.write_bytes(b"{}")
    (folder / at_rest_state.RECORD_NAME).symlink_to(target)
    assert crypto_erase._take_record(folder) == (None, "left"), "something is at the name: never said as absent"
    assert target.read_bytes() == b"{}"


def test_no_record_is_absent_and_nothing_is_created(tmp_path):
    folder = tmp_path / "f"
    folder.mkdir()
    assert crypto_erase._take_record(folder) == (None, "absent")
    assert list(folder.iterdir()) == []


@posix_fs
@sqlcipher_only
def test_the_erase_destroys_the_record_before_the_keys_and_the_bulk_steps(tmp_path, monkeypatch):
    data = tmp_path / "OOS data"
    data.mkdir()
    main = data / crypto_erase._MAIN_DB
    _encrypted_db(main)
    _forget_evidence()
    rec = _record(main)
    before = rec.read_bytes()
    kept = _Kept(rec)
    seen: list[bool] = []
    real_keys = crypto_erase._destroy_keys_folder

    def keys_step(*a, **k):
        seen.append(rec.exists())
        return real_keys(*a, **k)

    monkeypatch.setattr(crypto_erase, "_destroy_keys_folder", keys_step)
    report = crypto_erase.quick_crypto_erase(confirm=True, data_dir=data)
    assert seen == [False], "gone before the key files, so before every bulk step after them"
    assert report["at_rest_record"] == "destroyed" and report["corpus_encryption"] == "encrypted"
    assert kept.read() != before


@posix_only
def test_the_plaintext_path_destroys_the_record_with_the_first_page(tmp_path, monkeypatch):
    data = tmp_path / "OOS data"
    data.mkdir()
    main = data / crypto_erase._MAIN_DB
    main.write_bytes(os.urandom(8192))
    rec = main.parent / at_rest_state.RECORD_NAME
    rec.write_text(json.dumps({"version": 1, "stores": {}}), encoding="utf-8")
    before = rec.read_bytes()
    kept = _Kept(rec)
    seen: list[bool] = []
    real_rewrite = crypto_erase._rewrite_plain

    def rewrite(*a, **k):
        seen.append(rec.exists() or kept.read() == before)
        return real_rewrite(*a, **k)

    monkeypatch.setattr(crypto_erase, "_rewrite_plain", rewrite)
    report = crypto_erase.quick_crypto_erase(confirm=True, data_dir=data)
    assert report["at_rest_record"] == "destroyed"
    assert kept.read() != before
    assert seen and True not in seen, "never still there when the body rewrite (the bulk work) runs"


def test_a_record_left_says_key_material_may_remain_and_is_never_clean(tmp_path, monkeypatch):
    data = tmp_path / "OOS data"
    data.mkdir()
    main = data / crypto_erase._MAIN_DB
    main.write_bytes(os.urandom(8192))
    monkeypatch.setattr(crypto_erase, "_take_record", lambda folder, dfd=None: (None, "left"))
    report = crypto_erase.quick_crypto_erase(confirm=True, data_dir=data)
    assert report["at_rest_record"] == "left"
    assert "key material may remain" in report["limit"]
    assert "nothing in the erased library can be read" not in report["limit"]
    js = (_ROOT / "src" / "static" / "app-backup.js").read_text(encoding="utf-8")
    assert 'const recordLeft = r.at_rest_record === "left";' in js and "&& !recordLeft && !copiesShort && !segShort" in js
    assert "so key material may remain on the disk: the erase may be incomplete." in js


def test_the_record_left_sentence_is_in_every_locale():
    key = ("The app’s at-rest record could not be overwritten and removed, so key material may remain on the disk: the erase may be "
           "incomplete.")
    for f in (_ROOT / "src" / "static" / "locales").glob("*.json"):
        assert json.loads(f.read_text(encoding="utf-8")).get(key), f.name


# ---------------------------------------------------------------- (3) never carried


def test_no_writer_of_a_backup_export_field_file_or_bundle_names_the_record():
    """Every backup, export, field-data and diagnostic writer takes named files; none may name the record. Only the module that
    keeps it, the erase that destroys it and the scope list of the app's own names (which lets the erase remove it) may."""
    allowed = {"src/database/at_rest_state.py", "src/safety/crypto_erase.py", "src/safety/data_scope.py"}
    hits = []
    for path in sorted((_ROOT / "src").rglob("*")):
        if path.suffix not in (".py", ".js", ".html") or "__pycache__" in path.parts:
            continue
        rel = path.relative_to(_ROOT).as_posix()
        text = path.read_text(encoding="utf-8", errors="replace")
        named = at_rest_state.RECORD_NAME in text or "at_rest_state import RECORD_NAME" in text \
            or "at_rest_state.RECORD_NAME" in text or "_read_record_at(" in text or "_record_bytes(" in text
        if named and rel not in allowed:
            hits.append(rel)
    assert hits == []
    from src.backup import artifact

    for names in (artifact._STATE_FILES, artifact._LOG_FILES):
        assert not set(names) & at_rest_state.NEVER_CARRIED


def test_the_status_carries_no_field_of_the_record_but_its_time(tmp_path):
    main = tmp_path / "open_omniscience.db"
    main.write_bytes(os.urandom(8192))
    rec = _record(main)
    secret = json.loads(rec.read_text(encoding="utf-8"))["binding_key"]
    st = at_rest_state.status(main)
    flat = json.dumps(st, default=str)
    assert secret not in flat and '"mac"' not in flat and '"ino"' not in flat


def test_a_backup_never_carries_the_record(tmp_path):
    from fastapi.testclient import TestClient

    from src.api.main import app
    from src.backup.artifact import write_backup_v2
    from src.paths import data_dir

    with TestClient(app):
        rec = data_dir() / at_rest_state.RECORD_NAME
        planted = not rec.exists()
        marker = os.urandom(32).hex()
        if planted:
            rec.write_text(json.dumps({"version": 1, "binding_key": marker, "stores": {}}), encoding="utf-8")
        else:
            marker = json.loads(rec.read_text(encoding="utf-8")).get("binding_key") or marker
        try:
            dest = tmp_path / "b.oobak"
            write_backup_v2(dest)
            import zipfile

            with zipfile.ZipFile(dest) as zf:
                for info in zf.infolist():
                    assert Path(info.filename).name not in at_rest_state.NEVER_CARRIED
                    assert marker.encode() not in zf.read(info.filename)
        finally:
            if planted:
                rec.unlink(missing_ok=True)


# ---------------------------------------------------------------- (4) an entry goes with its file


def test_forget_removes_the_entry_and_never_makes_a_record(tmp_path):
    main = tmp_path / "open_omniscience.db"
    main.write_bytes(os.urandom(8192))
    at_rest_state.forget("corpus", main)
    assert not (tmp_path / at_rest_state.RECORD_NAME).exists(), "no record: nothing is made"
    rec = _record(main)
    at_rest_state.forget("corpus", main)
    doc = json.loads(rec.read_text(encoding="utf-8"))
    assert "corpus" not in doc["stores"] and doc["binding_key"]


def test_a_plaintext_open_removes_the_entry_whole(tmp_path):
    db = tmp_path / "open_omniscience.db"
    db.write_bytes(os.urandom(8192))
    rec = _record(db)
    connect_module._note_open(db, keyed=False)  # what a plaintext open of the same file does (a decrypted store)
    at_rest_state.note_main_open(db)
    assert "corpus" not in json.loads(rec.read_text(encoding="utf-8"))["stores"]


def test_the_corpus_swap_and_the_lane_switch_forget_the_entry():
    import inspect

    from src.backup import merge
    from src.database import rebuild

    swap = inspect.getsource(merge.swap_in_corpus)
    assert 'at_rest_state.forget("corpus", at_rest_state.library_name(target))' in swap and swap.index("finally:") < swap.index("at_rest_state.forget")
    lane = inspect.getsource(rebuild._switch_lane_name)
    assert 'at_rest_state.forget(f"lane:{kind}", target)' in lane


def test_a_replaced_corpus_loses_its_entry(tmp_path, monkeypatch):
    from src.backup import merge
    from src.database import library_generation

    target = tmp_path / "open_omniscience.db"
    target.write_bytes(os.urandom(8192))
    rec = _record(target)
    working = tmp_path / "working.db"
    working.write_bytes(os.urandom(8192))
    import contextlib as _cl

    monkeypatch.setattr(library_generation, "swap_window", lambda w: _cl.nullcontext())
    monkeypatch.setattr(library_generation, "disk_changing", lambda: None)
    monkeypatch.setattr(merge, "_clear_stale_side_files", lambda *a, **k: None)
    merge.swap_in_corpus(working, target)
    assert "corpus" not in json.loads(rec.read_text(encoding="utf-8"))["stores"]


# ---------------------------------------------------------------- the two security reads' findings


def test_a_record_with_a_second_name_is_never_written_or_removed(tmp_path):
    folder = tmp_path / "f"
    folder.mkdir()
    rec = folder / at_rest_state.RECORD_NAME
    rec.write_bytes(b'{"version": 1, "stores": {}}')
    other = tmp_path / "someone-else.json"
    os.link(rec, other)  # the name is a hard link to another file: writing it would write that file
    assert crypto_erase._take_record(folder) == (None, "left")
    assert rec.exists() and other.read_bytes() == b'{"version": 1, "stores": {}}'


@pytest.mark.parametrize("mac", ["é" * 64, "zz" * 32, "ab", 7, None])
def test_a_crafted_mac_is_no_match_and_never_an_error(tmp_path, mac):
    key, head = os.urandom(32), os.urandom(16)
    doc = {"binding_key": key.hex(), "stores": {}}
    entry = {"read_back_with_key": True, "dev": 1, "ino": 2, "mac": mac}
    assert at_rest_state.entry_names(entry, (1, 2, head), doc) is False
    raw = json.dumps({"version": 1, "binding_key": key.hex(), "stores": {"corpus": entry}}).encode()
    assert at_rest_state.record_names_identity(raw, (1, 2), head) is False


def _legacy_record(folder: Path) -> Path:
    rec = folder / at_rest_state.RECORD_NAME
    salt = os.urandom(16).hex()
    rec.write_text(json.dumps({"version": 1, "stores": {
        "corpus": {"read_back_with_key": True, "dev": 1, "ino": 2, "head": salt},
        "lane:osm": {"read_back_with_key": True, "dev": 1, "ino": 3, "head": os.urandom(16).hex()},
    }}), encoding="utf-8")
    return rec


def test_a_salt_older_builds_wrote_is_dropped_from_every_entry_on_read_and_write(tmp_path):
    rec = _legacy_record(tmp_path)
    doc = at_rest_state._read_record_at(rec)
    assert all("head" not in e for e in doc["stores"].values())
    assert all("head" not in e for e in at_rest_state._serialisable(
        {"stores": json.loads(rec.read_text(encoding="utf-8"))["stores"]})["stores"].values())
    at_rest_state.forget("custody", tmp_path / "open_omniscience.db")  # no such entry: the record is still rewritten clean
    on_disk = json.loads(rec.read_text(encoding="utf-8"))
    assert set(on_disk["stores"]) == {"corpus", "lane:osm"}
    assert all("head" not in e for e in on_disk["stores"].values())


def test_the_scrub_on_open_rewrites_only_a_legacy_record_and_never_makes_one(tmp_path):
    at_rest_state._scrub_legacy(tmp_path / at_rest_state.RECORD_NAME)
    assert list(tmp_path.iterdir()) == []
    rec = _legacy_record(tmp_path)
    at_rest_state._scrub_legacy(rec)
    assert "head" not in rec.read_text(encoding="utf-8")
    ino = os.stat(rec).st_ino
    at_rest_state._scrub_legacy(rec)  # clean now: left as it is
    assert os.stat(rec).st_ino == ino


@posix_fs
def test_the_erase_takes_the_record_in_the_data_folder_with_no_main_database(tmp_path):
    data = tmp_path / "OOS data"
    data.mkdir()
    rec = data / at_rest_state.RECORD_NAME
    before = b'{"version": 1, "stores": {}}'
    rec.write_bytes(before)
    kept = _Kept(rec)
    report = crypto_erase.quick_crypto_erase(confirm=True, data_dir=data)
    assert report["at_rest_record"] == "destroyed"
    assert not rec.exists() and kept.read() != before


# ---------------------------------------------------------------- the coordinator's order: page 1, the record, then the logs


@sqlcipher_only
def test_the_record_goes_after_page_one_and_before_any_log_is_rewritten(tmp_path, monkeypatch):
    """Row 624: the store is one this process reads under its key and still holds open when the erase starts, as the app's pool
    does (R819 (1)): a store read and closed again is not that evidence, on any platform. The connection is closed only after the
    erase; on Windows the database it holds keeps its name (an open file cannot be deleted there), with its first page destroyed."""
    data = tmp_path / "OOS data"
    data.mkdir()
    main = data / crypto_erase._MAIN_DB
    _encrypted_db(main)
    held = connect(main, key=_PW, check_same_thread=False)  # in-process evidence: the encrypted path, head-only
    try:
        _the_record_goes_after_page_one(data, main, monkeypatch)
    finally:
        held.close()


def _the_record_goes_after_page_one(data: Path, main: Path, monkeypatch) -> None:
    rec = _record(main)
    real_resolve = crypto_erase._resolve
    monkeypatch.setattr(crypto_erase, "_resolve", lambda d: {**real_resolve(d), "main_db": main})
    wal = main.with_name(main.name + "-wal")
    wal.write_bytes(os.urandom(64 * 1024))
    order: list[str] = []
    real_overwrite, real_shred = crypto_erase._overwrite, crypto_erase._shred

    def overwrite(p, *a, **k):
        if Path(p) == main:
            order.append("page1" if rec.exists() else "page1-after-record")
        return real_overwrite(p, *a, **k)

    def shred(p, *a, **k):
        if Path(p) == wal:
            order.append("log-with-record" if rec.exists() else "log")
        return real_shred(p, *a, **k)

    monkeypatch.setattr(crypto_erase, "_overwrite", overwrite)
    monkeypatch.setattr(crypto_erase, "_shred", shred)
    report = crypto_erase.quick_crypto_erase(confirm=True, data_dir=data)
    assert report["at_rest_record"] == "destroyed" and report["corpus_encryption"] == "encrypted"
    assert order[0] == "page1" and "log" in order and "log-with-record" not in order


@posix_only
def test_the_plaintext_path_takes_the_record_before_its_logs(tmp_path, monkeypatch):
    # Row 592: no keyed read an earlier test of this process recorded may name the inode this test's store is handed (a reused inode
    # read as "encrypted" skips the plaintext path this test is about; seen in CI).
    _forget_evidence()
    data = tmp_path / "OOS data"
    data.mkdir()
    main = data / crypto_erase._MAIN_DB
    main.write_bytes(os.urandom(8192))
    main.with_name(main.name + "-wal").write_bytes(os.urandom(64 * 1024))
    rec = main.parent / at_rest_state.RECORD_NAME
    rec.write_text(json.dumps({"version": 1, "stores": {}}), encoding="utf-8")
    real_resolve = crypto_erase._resolve
    monkeypatch.setattr(crypto_erase, "_resolve", lambda d: {**real_resolve(d), "main_db": main})
    order: list[tuple[str, bool]] = []
    real_fast = crypto_erase._fast_destroy

    def fast(fd, kind):
        order.append((kind, rec.exists()))
        return real_fast(fd, kind)

    monkeypatch.setattr(crypto_erase, "_fast_destroy", fast)
    report = crypto_erase.quick_crypto_erase(confirm=True, data_dir=data)
    assert report["at_rest_record"] == "destroyed"
    assert order[0] == ("head", True), "the first page first, the record still there"
    assert ("whole", False) in order and ("whole", True) not in order, "the record is gone before the log is rewritten"


# ---------------------------------------------------------------- the reads of PR #2387 (row 400)


@posix_fs
def test_a_record_too_large_or_not_a_regular_file_is_left_never_absent(tmp_path):
    folder = tmp_path / "f"
    folder.mkdir()
    rec = folder / at_rest_state.RECORD_NAME
    rec.write_bytes(b" " * (at_rest_state.RECORD_MAX_BYTES + 1))
    assert crypto_erase._take_record(folder) == (None, "left")
    rec.unlink()
    os.mkfifo(rec)
    assert crypto_erase._take_record(folder) == (None, "left")


@posix_fs
def test_the_record_s_leftover_write_copies_are_overwritten_and_removed(tmp_path):
    folder = tmp_path / "f"
    folder.mkdir()
    tmp = folder / (at_rest_state.RECORD_NAME + ".tmp.123.456")
    before = b'{"version": 1, "binding_key": "' + os.urandom(32).hex().encode() + b'"}'
    tmp.write_bytes(before)
    kept = _Kept(tmp)
    mine = folder / "notes.tmp.1"
    mine.write_bytes(b"not the app's")
    crypto_erase._take_record(folder)
    assert not tmp.exists() and kept.read() != before
    assert mine.read_bytes() == b"not the app's"


@posix_only
def test_a_plaintext_path_that_stops_before_its_record_step_leaves_the_record_to_the_record_pass(tmp_path, monkeypatch):
    data = tmp_path / "OOS data"
    data.mkdir()
    main = data / crypto_erase._MAIN_DB
    main.write_bytes(os.urandom(8192))
    rec = main.parent / at_rest_state.RECORD_NAME
    before = b'{"version": 1, "stores": {}}'
    rec.write_bytes(before)
    kept = _Kept(rec)
    real_resolve = crypto_erase._resolve
    monkeypatch.setattr(crypto_erase, "_resolve", lambda d: {**real_resolve(d), "main_db": main})
    monkeypatch.setattr(crypto_erase, "_open_and_unlink_plain_at",
                        lambda db, pin, generation, missed, taken: crypto_erase._untouched("unidentified"))
    report = crypto_erase.quick_crypto_erase(confirm=True, data_dir=data)
    assert report["at_rest_record"] == "destroyed", "overwritten in the record pass, never left to step 6's unlink alone"
    assert kept.read() != before


@sqlcipher_only
def test_the_shm_head_is_zeroed_after_the_record(tmp_path, monkeypatch):
    data = tmp_path / "OOS data"
    data.mkdir()
    main = data / crypto_erase._MAIN_DB
    _encrypted_db(main)
    connect(main, key=_PW).close()
    rec = _record(main)
    shm = main.with_name(main.name + "-shm")
    shm.write_bytes(os.urandom(32 * 1024))
    real_resolve = crypto_erase._resolve
    monkeypatch.setattr(crypto_erase, "_resolve", lambda d: {**real_resolve(d), "main_db": main})
    seen: list[bool] = []
    real_overwrite = crypto_erase._overwrite

    def overwrite(p, *a, **k):
        if Path(p) == shm:
            seen.append(rec.exists())
        return real_overwrite(p, *a, **k)

    monkeypatch.setattr(crypto_erase, "_overwrite", overwrite)
    crypto_erase.quick_crypto_erase(confirm=True, data_dir=data)
    assert seen and True not in seen, "the coordinator's order: page 1, the record, then the -shm"


def test_a_crafted_deeply_nested_record_never_raises(tmp_path):
    main = tmp_path / "open_omniscience.db"
    main.write_bytes(os.urandom(4096))
    rec = tmp_path / at_rest_state.RECORD_NAME
    rec.write_bytes(b"[" * 60000)
    assert at_rest_state._read_record_at(rec)["stores"] == {}
    assert at_rest_state._holds_legacy(rec.read_bytes()) is False
    assert at_rest_state.record_names_identity(rec.read_bytes(), _ident(main), main.read_bytes()[:16]) is False
    at_rest_state.forget("corpus", main)


def test_the_record_names_no_file_swapped_in_after_the_keyed_read(tmp_path, monkeypatch):
    main = tmp_path / "open_omniscience.db"
    main.write_bytes(os.urandom(8192))
    expect = at_rest_state._mark(main)
    main.unlink()
    main.write_bytes(os.urandom(8192))  # another file at the name since the keyed read
    monkeypatch.setattr(at_rest_state, "stores", lambda m=None: [("corpus", main)])
    at_rest_state.record_encrypted("corpus", main, expect=expect)
    entry = at_rest_state.read_record(main)["stores"]["corpus"]
    assert "mac" not in entry and "ino" not in entry, "no identity: never evidence"


@sqlcipher_only
def test_a_plaintext_file_at_the_probe_is_never_encrypted(tmp_path):
    import sqlite3

    p = tmp_path / "custody_log.db"
    con = sqlite3.connect(p)
    con.execute("CREATE TABLE t(x)")
    con.commit()
    con.close()
    out = at_rest_state._probe(p, _PW)
    assert out["state"] != "encrypted"


# ---------------------------------------------------------------- the delta reads of 0da0c37de (row 400)


def test_the_write_copies_are_overwritten_without_pwrite(tmp_path, monkeypatch):
    """Windows has no ``os.pwrite``: the copies are written with lseek + write, and nothing of the pass raises."""
    folder = tmp_path / "f"
    folder.mkdir()
    tmp = folder / (at_rest_state.RECORD_NAME + ".tmp.1.2")
    tmp.write_bytes(b'{"binding_key": "' + os.urandom(32).hex().encode() + b'"}')
    scope_os(monkeypatch, crypto_erase)._hidden.add("pwrite")
    assert crypto_erase._take_record(folder) == (None, "destroyed")
    assert not tmp.exists()


def test_a_write_copy_that_cannot_be_overwritten_makes_the_record_left(tmp_path, monkeypatch):
    folder = tmp_path / "f"
    folder.mkdir()
    (folder / at_rest_state.RECORD_NAME).write_bytes(b'{"stores": {}}')
    tmp = folder / (at_rest_state.RECORD_NAME + ".tmp.1.2")
    tmp.write_bytes(b'{"binding_key": "00"}')
    real_open = os.open

    def refuse(path, flags, *a, **k):
        if ".tmp." in str(path):
            raise PermissionError("read-only")
        return real_open(path, flags, *a, **k)

    scope_os(monkeypatch, crypto_erase, open=refuse)
    assert crypto_erase._take_record(folder)[1] == "left", "key material possibly remaining: never destroyed"
    assert crypto_erase._drop_record_temps(folder) == "left"


def test_a_write_copy_that_raises_anything_never_stops_the_pass(tmp_path, monkeypatch):
    folder = tmp_path / "f"
    folder.mkdir()
    (folder / (at_rest_state.RECORD_NAME + ".tmp.1.2")).write_bytes(b"{}")

    def boom(*a, **k):
        raise AttributeError("no such call here")

    monkeypatch.setattr(crypto_erase, "_drop_one_temp", boom)
    assert crypto_erase._drop_record_temps(folder) == "left"
    assert crypto_erase._take_record(folder)[1] == "left"


def test_no_write_copy_is_absent(tmp_path):
    folder = tmp_path / "f"
    folder.mkdir()
    assert crypto_erase._drop_record_temps(folder) == "absent"


@posix_only
def test_other_folders_records_go_before_the_plaintext_store_s_log(tmp_path, monkeypatch):
    """The data folder's record is taken before the plaintext path rewrites its -wal whole (a long write that can be stopped)."""
    data = tmp_path / "OOS data"
    data.mkdir()
    outside = tmp_path / "corpus elsewhere"
    outside.mkdir()
    main = outside / crypto_erase._MAIN_DB
    main.write_bytes(os.urandom(8192))
    main.with_name(main.name + "-wal").write_bytes(os.urandom(64 * 1024))
    data_rec = data / at_rest_state.RECORD_NAME
    data_rec.write_text(json.dumps({"version": 1, "stores": {}}), encoding="utf-8")
    real_resolve = crypto_erase._resolve
    monkeypatch.setattr(crypto_erase, "_resolve", lambda d: {**real_resolve(d), "main_db": main})
    seen: list[tuple[str, bool]] = []
    real_fast = crypto_erase._fast_destroy

    def fast(fd, kind):
        seen.append((kind, data_rec.exists()))
        return real_fast(fd, kind)

    monkeypatch.setattr(crypto_erase, "_fast_destroy", fast)
    report = crypto_erase.quick_crypto_erase(confirm=True, data_dir=data)
    assert report["at_rest_record"] == "destroyed"
    assert seen and all(not there for _kind, there in seen), "the data folder's record went before the plaintext path began"


def test_a_mark_that_could_not_be_taken_binds_nothing(tmp_path, monkeypatch):
    main = tmp_path / "open_omniscience.db"
    main.write_bytes(os.urandom(8192))
    monkeypatch.setattr(at_rest_state, "stores", lambda m=None: [("corpus", main)])
    at_rest_state.record_encrypted("corpus", main, expect=None)
    entry = at_rest_state.read_record(main)["stores"]["corpus"]
    assert "mac" not in entry and "ino" not in entry, "no mark before the keyed read: never evidence"


@sqlcipher_only
def test_a_fresh_encryption_binds_the_file_marked_before_its_read_back(tmp_path, monkeypatch):
    import sqlite3

    from src.database import encrypt_tool

    p = tmp_path / "custody_log.db"
    con = sqlite3.connect(p)
    con.execute("CREATE TABLE t(x)")
    con.executemany("INSERT INTO t VALUES (?)", [("row",)] * 50)
    con.commit()
    con.close()
    marks: dict = {}
    real_counts = encrypt_tool._table_counts_safe

    def counts(path, key):
        assert "before_read" in marks, "the mark is taken before the keyed read-back"
        return real_counts(path, key)

    monkeypatch.setattr(encrypt_tool, "_table_counts_safe", counts)
    encrypt_tool.encrypt_database(p, _PW, marks=marks)
    assert p.read_bytes()[:16] != b"SQLite format 3\x00", "the file was encrypted"
    mark = marks["before_read"]
    assert mark is not None and (mark[0], mark[1]) == _ident(p)


def test_a_folder_that_cannot_be_listed_says_its_write_copies_are_left(tmp_path, monkeypatch):
    folder = tmp_path / "f"
    folder.mkdir()
    real_listdir = os.listdir

    def refuse(path):
        if str(path) == str(folder):
            raise PermissionError("no read")
        return real_listdir(path)

    scope_os(monkeypatch, crypto_erase, listdir=refuse)
    assert crypto_erase._drop_record_temps(folder) == "left"


def test_a_vanished_write_copy_is_absent_never_destroyed(tmp_path, monkeypatch):
    folder = tmp_path / "f"
    folder.mkdir()
    scope_os(monkeypatch, crypto_erase, listdir=lambda d: [at_rest_state.RECORD_NAME + ".tmp.9.9"])
    assert crypto_erase._drop_record_temps(folder) == "absent"
    assert crypto_erase._take_record(folder) == (None, "absent")


@sqlcipher_only
def test_encrypt_store_passes_the_mark_taken_before_the_read_back(tmp_path, monkeypatch):
    import sqlite3

    from src.database import encrypt_tool

    p = tmp_path / "custody_log.db"
    con = sqlite3.connect(p)
    con.execute("CREATE TABLE t(x)")
    con.commit()
    con.close()
    seen: dict = {}
    real_record = at_rest_state.record_encrypted

    def record(name, main=None, expect=at_rest_state._UNSET):
        seen["expect"] = expect
        return real_record(name, main, expect=("swapped", 0, b"x" * 16))  # as if another file took the name after the mark

    monkeypatch.setattr(at_rest_state, "stores", lambda m=None: [("custody", p)])
    monkeypatch.setattr(at_rest_state, "record_encrypted", record)
    encrypt_tool.encrypt_store("custody", p, _PW)
    assert seen.get("expect") is not None and (seen["expect"][0], seen["expect"][1]) == _ident(p), \
        "encrypt_store hands record_encrypted the mark taken before the keyed read-back"


def test_a_write_copy_whose_name_could_not_be_removed_is_left(tmp_path, monkeypatch):
    folder = tmp_path / "f"
    folder.mkdir()
    (folder / (at_rest_state.RECORD_NAME + ".tmp.1.2")).write_bytes(b"{}")
    real_unlink = os.unlink

    def refuse(path, *a, **k):
        if ".tmp." in str(path):
            raise PermissionError("busy")
        return real_unlink(path, *a, **k)

    scope_os(monkeypatch, crypto_erase, unlink=refuse)
    assert crypto_erase._drop_record_temps(folder) == "left", "overwritten, but its name remains: never destroyed"
