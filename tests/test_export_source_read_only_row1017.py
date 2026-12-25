"""Row 1017 (R1012): the re-encryption export reads its plaintext source through a READ-ONLY open.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

The app's own connections on a plaintext store use the standard library's SQLite; the export uses sqlcipher3. Two SQLite
libraries in one process do not see each other's POSIX locks, so an export that opened its source read-write could, when it
closed, checkpoint and remove a ``-wal`` an app connection still had open, and that connection's next commits went to the
removed file. A read-only open never checkpoints, truncates or removes a log it does not own, and still reads every committed
page, the ones only in the ``-wal`` included.
"""

from __future__ import annotations

import contextlib
import inspect
import sqlite3
from pathlib import Path

import pytest

from src.database import connect as connect_mod
from src.database import encrypt_tool
from src.database.connect import ExportSourceUnreadable, is_encrypted_file, reencrypt_plain_to

_KEY = "a-long-enough-passphrase-for-row-1017-Zt8"


def _app_connection(path: Path) -> sqlite3.Connection:
    """The app's shape: a standard-library connection in WAL mode whose commits stay in the ``-wal`` (no checkpoint)."""
    conn = sqlite3.connect(str(path), check_same_thread=False)
    assert conn.execute("PRAGMA journal_mode=WAL").fetchone()[0].lower() == "wal"
    conn.execute("PRAGMA wal_autocheckpoint=0")
    conn.execute("CREATE TABLE notes(x TEXT)")
    conn.execute("INSERT INTO notes VALUES ('in the log only')")
    conn.commit()
    return conn


def _encrypted_rows(path: Path) -> list[str]:
    from sqlcipher3 import dbapi2 as sqc

    conn = sqc.connect(str(path))
    try:
        conn.execute("PRAGMA key = '" + _KEY + "'")
        return [r[0] for r in conn.execute("SELECT x FROM notes ORDER BY rowid")]
    finally:
        conn.close()


def _plain_rows(path: Path) -> list[str]:
    conn = sqlite3.connect(str(path))
    try:
        return [r[0] for r in conn.execute("SELECT x FROM notes ORDER BY rowid")]
    finally:
        conn.close()


def test_a_committed_row_only_in_the_wal_arrives_in_the_encrypted_copy(tmp_path):
    src = tmp_path / "custody_log.db"
    app = _app_connection(src)
    try:
        assert Path(str(src) + "-wal").stat().st_size > 0
        out = reencrypt_plain_to(src, tmp_path / "enc.db", _KEY)
        assert is_encrypted_file(out) and _encrypted_rows(out) == ["in the log only"]
    finally:
        app.close()


def test_the_app_connections_later_writes_survive_the_exports_close(tmp_path):
    src = tmp_path / "custody_log.db"
    app = _app_connection(src)
    wal = Path(str(src) + "-wal")
    try:
        before = wal.stat().st_ino
        reencrypt_plain_to(src, tmp_path / "enc.db", _KEY)
        assert wal.exists() and wal.stat().st_ino == before  # the export's close left the app's log where it was
        app.execute("INSERT INTO notes VALUES ('written after the export')")
        app.commit()
        assert _plain_rows(src) == ["in the log only", "written after the export"]  # another reader sees the new commit
    finally:
        app.close()
    assert _plain_rows(src) == ["in the log only", "written after the export"]  # and the app's close kept it


def test_a_source_that_cannot_be_copied_is_refused_and_never_opened_by_sqlcipher3(tmp_path, monkeypatch):
    """Row 1020 (R1015) supersedes the read-only open: the source is read by the standard library's backup only."""
    from sqlcipher3 import dbapi2 as sqc

    src = tmp_path / "custody_log.db"
    sqlite3.connect(str(src)).execute("CREATE TABLE notes(x TEXT)").connection.commit()
    opened: list[str] = []
    real = sqc.connect

    def _spy(target, *a, **k):
        opened.append(str(target))
        return real(target, *a, **k)

    def _refuse(*_a, **_k):
        raise sqlite3.OperationalError("unable to open database file")

    monkeypatch.setattr(sqc, "connect", _spy)
    monkeypatch.setattr(connect_mod, "_backup_plain", _refuse)
    with pytest.raises(ExportSourceUnreadable) as refused:
        reencrypt_plain_to(src, tmp_path / "enc.db", _KEY)
    assert opened == []
    said = str(refused.value)
    assert said == "custody_log.db could not be copied for encryption, so it was not encrypted and stays as it is"
    assert refused.value.__cause__ is None and refused.value.__suppress_context__  # no driver text carried along
    assert sorted(p.name for p in tmp_path.iterdir()) == ["custody_log.db"]  # no copy, no private folder


def test_a_refused_source_is_never_removed_or_replaced(tmp_path, monkeypatch):
    src = tmp_path / "custody_log.db"
    conn = sqlite3.connect(str(src))
    conn.execute("CREATE TABLE notes(x TEXT)")
    conn.execute("INSERT INTO notes VALUES ('kept')")
    conn.commit()
    conn.close()
    before = src.read_bytes()

    def _refused(*_a, **_k):
        raise ExportSourceUnreadable("custody_log.db could not be copied for encryption, so it was not encrypted and stays as it is")

    monkeypatch.setattr(encrypt_tool, "reencrypt_plain_to", _refused)
    for library in (False, True):
        # said as the tool's own refusal (the unlock and the encrypt button answer it with its fixed words), chain cut
        with pytest.raises(encrypt_tool.EncryptToolError, match="could not be copied for encryption") as said:
            encrypt_tool._export_and_swap(src, _KEY, "t1017", library, [])
        assert said.value.__cause__ is None and said.value.__suppress_context__
        assert src.read_bytes() == before and not is_encrypted_file(src)
        assert sorted(p.name for p in tmp_path.iterdir()) == ["custody_log.db"]


def test_the_refusal_is_keyed_in_every_locale_and_read_back_by_the_page():
    import json
    import shutil
    import subprocess

    from tests.js_source_helper import function_source

    root = Path(__file__).resolve().parents[1]
    frame = connect_mod.EXPORT_SOURCE_UNREADABLE
    for lang in ("en", "fr", "de", "es", "pt", "ru", "ar", "zh", "ja", "hi", "bn", "id"):
        said = json.loads((root / "src" / "static" / "locales" / f"{lang}.json").read_text(encoding="utf-8")).get(frame)
        assert said and said.count("{name}") == 1, lang
    if shutil.which("node") is None:
        pytest.skip("node is not installed")
    core = (root / "src" / "static" / "app-core.js").read_text(encoding="utf-8")
    import re

    size_re = re.search(r'const _OO_SIZE_RE = ("[^"\n]*");', core)
    assert size_re
    fr = json.loads((root / "src" / "static" / "locales" / "fr.json").read_text(encoding="utf-8"))
    script = (
        "const FR = " + json.dumps(fr, ensure_ascii=False) + ";\n"
        "globalThis.OOI18N = { t: (s) => FR[s] || s, tf: (s, v) => (FR[s] || s).replace(/\\{(\\w+)\\}/g, (m, k) => v[k] != null ? String(v[k]) : m) };\n"
        "globalThis.window = globalThis;\n"
        "function _sizeText(b) { return String(b); }\n"
        "const _OO_SPACE_WHAT = {}; const _OO_SPACE_RES = [];\n"
        "const _OO_SIZE_RE = " + size_re.group(1) + ";\n"
        + function_source(core, "ooServerText")
        + "\nconsole.log(JSON.stringify(ooServerText(" + json.dumps(frame.format(name="open_omniscience.db")) + ")));\n"
    )
    run = subprocess.run(["node", "-"], input=script, capture_output=True, text=True, encoding="utf-8", timeout=60, check=False)
    assert run.returncode == 0, run.stderr[-2000:]
    assert json.loads(run.stdout) == fr[frame].replace("{name}", "\u2068open_omniscience.db\u2069")


def test_the_export_reads_its_source_through_a_private_copy_only():
    body = inspect.getsource(connect_mod.reencrypt_plain_to)
    assert "with private_plain_copy(src_p) as copy:" in body
    assert "sqc.connect(str(copy))" in body
    assert "sqc.connect(str(src_p))" not in body and "_read_only_target(src_p" not in body


# --- R1013 (amends R1012 (1)), then R1015 (row 1020): a drained store, read through a private copy ---------------------------


def _wal_store(path: Path) -> None:
    conn = sqlite3.connect(str(path))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE notes(x TEXT)")
    conn.execute("INSERT INTO notes VALUES ('kept')")
    conn.commit()
    conn.close()


def test_neither_the_library_nor_another_store_is_ever_opened_by_sqlcipher3(tmp_path, monkeypatch):
    """Row 1020 (R1015): sqlcipher3 opens only the private copy and the encrypted copy, never the live plaintext file."""
    from sqlcipher3 import dbapi2 as sqc

    opened: list[str] = []
    real = sqc.connect

    def _spy(target, *a, **k):
        opened.append(str(target))
        return real(target, *a, **k)

    monkeypatch.setattr(sqc, "connect", _spy)

    class _Stop(Exception):
        pass

    def _stop(*_a, **_k):
        raise _Stop

    monkeypatch.setattr(encrypt_tool, "_link_retired", _stop)  # stop at the swap: only the reads are looked at
    for name, library in (("custody_log.db", False), ("corpus.db", True)):
        src = tmp_path / name
        _wal_store(src)
        with pytest.raises(_Stop):
            encrypt_tool._export_and_swap(src, _KEY, "t1017", library, [])
        assert opened and not any(Path(t.split("?")[0].removeprefix("file:")).name == name for t in opened), opened
        opened.clear()


def test_a_wal_that_is_not_empty_just_before_the_read_refuses(tmp_path):
    src = tmp_path / "custody_log.db"
    _wal_store(src)
    seen = encrypt_tool._store_seen(src)
    Path(str(src) + "-wal").write_bytes(b"x" * 32)  # a frame written since the drain
    before = src.read_bytes()
    with pytest.raises(encrypt_tool.EncryptToolError, match="tried again at the next unlock"):
        encrypt_tool._export_drained(src, tmp_path / "custody_log.db.enc-t", _KEY, seen)
    assert src.read_bytes() == before and not (tmp_path / "custody_log.db.enc-t").exists()


def test_a_page_changed_in_place_during_the_read_refuses_even_with_size_and_time_kept(tmp_path, monkeypatch):
    """Only the bytes show it: the write is checkpointed back into the main file, the -wal emptied, the size and time put back."""
    import os

    src = tmp_path / "custody_log.db"
    _wal_store(src)
    encrypt_tool._drain_wal(src)
    seen = encrypt_tool._store_seen(src)
    st = os.stat(src)
    real = encrypt_tool.reencrypt_plain_to

    def _write_in_place(s, d, k, **kw):
        out = real(s, d, k, **kw)
        c = sqlite3.connect(str(src))
        c.execute("UPDATE notes SET x = 'edit'")  # same length: no page added
        c.commit()
        c.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        c.close()
        for side in ("-wal", "-shm"):
            Path(str(src) + side).unlink(missing_ok=True)
        os.utime(src, ns=(st.st_atime_ns, st.st_mtime_ns))
        return out

    monkeypatch.setattr(encrypt_tool, "reencrypt_plain_to", _write_in_place)
    with pytest.raises(encrypt_tool.EncryptToolError, match="tried again at the next unlock"):
        encrypt_tool._export_drained(src, tmp_path / "custody_log.db.enc-t", _KEY, seen)
    assert encrypt_tool._store_seen(src) == seen  # the cheap look alone would have missed it
    assert _plain_rows(src) == ["edit"]  # the write is kept in the plaintext


def test_a_read_that_fails_while_another_program_writes_is_a_refusal_in_fixed_words(tmp_path, monkeypatch):
    from sqlcipher3 import dbapi2 as sqc

    src = tmp_path / "custody_log.db"
    _wal_store(src)
    seen = encrypt_tool._store_seen(src)

    def _malformed(*_a, **_k):
        raise sqc.DatabaseError("database disk image is malformed")

    monkeypatch.setattr(encrypt_tool, "reencrypt_plain_to", _malformed)
    with pytest.raises(encrypt_tool.EncryptToolError) as said:
        encrypt_tool._export_drained(src, tmp_path / "x.enc", _KEY, seen)
    assert "malformed" not in str(said.value) and said.value.__cause__ is None
    # the store did not change: the failure is the copy's, never called another program's write
    assert str(said.value).startswith("custody_log.db could not be encrypted: its encrypted copy could not be made")


def test_a_failed_read_while_the_store_changed_is_called_a_change(tmp_path, monkeypatch):
    from sqlcipher3 import dbapi2 as sqc

    src = tmp_path / "custody_log.db"
    _wal_store(src)
    seen = encrypt_tool._store_seen(src)

    def _torn(*_a, **_k):
        c = sqlite3.connect(str(src))
        c.execute("INSERT INTO notes VALUES ('late')")
        c.commit()
        c.close()
        raise sqc.DatabaseError("database disk image is malformed")

    monkeypatch.setattr(encrypt_tool, "reencrypt_plain_to", _torn)
    with pytest.raises(encrypt_tool.EncryptToolError, match="changed while it was being encrypted"):
        encrypt_tool._export_drained(src, tmp_path / "x.enc", _KEY, seen)


def test_exports_beside_a_busy_standard_library_writer_lose_nothing_and_break_nothing(tmp_path, monkeypatch):
    """R1013 (iv): a writer thread of the app's own library commits all along, with frequent checkpoints, while the export runs
    again and again. The writer never fails (no SQLITE_PROTOCOL), no read error escapes in the driver's words, and every row it
    committed is in the plaintext at the end."""
    import threading
    import time

    src = tmp_path / "custody_log.db"
    _wal_store(src)

    class _Stop(Exception):
        pass

    def _stop(*_a, **_k):
        raise _Stop

    monkeypatch.setattr(encrypt_tool, "_link_retired", _stop)  # never swap under the live writer: the read is what is tested
    committed: list[int] = []
    writer_errors: list[BaseException] = []
    done = threading.Event()

    def _write():
        conn = sqlite3.connect(str(src), check_same_thread=False, timeout=30)
        conn.execute("PRAGMA wal_autocheckpoint=5")
        n = 0
        try:
            while not done.is_set():
                conn.execute("INSERT INTO notes VALUES (?)", (f"row {n} " + "x" * 2000,))
                conn.commit()
                committed.append(n)
                n += 1
                time.sleep(0.001)
        except BaseException as exc:  # noqa: BLE001  # recorded for the assertion below
            writer_errors.append(exc)
        finally:
            conn.close()

    thread = threading.Thread(target=_write)
    thread.start()
    outcomes: list[str] = []
    try:
        deadline = time.monotonic() + 6
        while time.monotonic() < deadline:
            try:
                encrypt_tool._export_and_swap(src, _KEY, "t1017", False, [])
            except _Stop:
                outcomes.append("read-clean")
            except encrypt_tool.EncryptToolError as refused:
                said = str(refused)
                assert "malformed" not in said and "protocol" not in said.lower(), said
                outcomes.append("refused")
    finally:
        done.set()
        thread.join(timeout=60)
    assert writer_errors == [], writer_errors
    assert outcomes and committed
    assert len(_plain_rows(src)) == len(committed) + 1  # every committed row kept, plus the first
    assert not list(tmp_path.glob("custody_log.db.enc-*"))  # every refused or stopped export removed its copy


_BUSY_ROWS = 400  # row 1102: the busy writer's working set (about 1.2 MB of row data)


@pytest.mark.parametrize("rounds", [30])
def test_the_private_copy_never_disturbs_a_busy_writer_of_the_other_library(tmp_path, rounds):
    """R1013 (iv), the read itself: a standard-library writer commits with no pause and checkpoints every few pages while the
    export reads the same file again and again. Since row 1020 the read is the standard library's own backup (it shares the
    writer's locks), so the writer never fails (with a sqlcipher3 read-only open that still rebuilt the -shm, it got
    SQLITE_PROTOCOL), and the store stays whole with every committed row.

    Row 1102: the writer rewrites a fixed set of rows (same row size, same pace, no pause), so the store stays near 1 MB.
    It used to grow without bound, and each round then exported a larger copy until a slow runner hit the 600 s limit."""
    import threading

    from sqlcipher3 import dbapi2 as sqc

    src = tmp_path / "custody_log.db"
    app = sqlite3.connect(str(src), check_same_thread=False)
    app.execute("PRAGMA journal_mode=WAL")
    app.execute("PRAGMA wal_autocheckpoint=5")
    app.execute("CREATE TABLE notes(id INTEGER PRIMARY KEY, seq INTEGER NOT NULL, x TEXT)")
    app.commit()
    app.execute("PRAGMA wal_checkpoint(TRUNCATE)")  # the schema in the main file, as after encrypt_tool's drain
    committed = [0]
    writer_errors: list[str] = []
    done = threading.Event()

    def _write():
        while not done.is_set():
            try:
                n = committed[0]
                app.execute(
                    "INSERT OR REPLACE INTO notes VALUES (?, ?, hex(randomblob(1500)))", (n % _BUSY_ROWS, n + 1)
                )
                app.commit()
                committed[0] += 1
            except Exception as exc:  # noqa: BLE001  # recorded for the assertion below
                writer_errors.append(type(exc).__name__ + ": " + str(exc)[:60])
                with contextlib.suppress(Exception):  # the next round tries again
                    app.rollback()

    thread = threading.Thread(target=_write)
    thread.start()
    try:
        for k in range(rounds):
            with contextlib.suppress(sqc.DatabaseError, ExportSourceUnreadable):  # a torn read: refused by encrypt_tool, never kept
                reencrypt_plain_to(src, tmp_path / f"e{k}.db", _KEY)
            (tmp_path / f"e{k}.db").unlink(missing_ok=True)
    finally:
        done.set()
        thread.join(timeout=60)
    assert writer_errors == [], writer_errors[:5]
    assert app.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    count, last = app.execute("SELECT count(*), coalesce(max(seq), 0) FROM notes").fetchone()
    assert (count, last) == (min(committed[0], _BUSY_ROWS), committed[0])
    app.close()


def test_the_tool_says_the_exports_refusal_word_for_word():
    assert encrypt_tool._SOURCE_UNREADABLE == connect_mod.EXPORT_SOURCE_UNREADABLE
