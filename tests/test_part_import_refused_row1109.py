"""Row 1109 (R1070): no library part is written on an unencrypted library.

A part load reads the live main file through the encrypting driver (sqlcipher3, which the ATTACH of the import's keyed
staged copy needs). On an unencrypted library the app's own connections hold that same file through the standard
library's SQLite, and two SQLite libraries in one process do not see each other's locks (row 1020: SIGBUS under a
sqlcipher3 open). So the part path is refused there, before anything is opened or written: phase 1 binds no article for
a part (every article goes into the main file the normal way, and the plan says why), and phase 2 opens nothing. ONE
guard, :func:`src.backup.part_import.parts_refusal`, decides from the file itself at the moment of asking."""
from __future__ import annotations

import ast
import inspect
import json
import os
import shutil
import sqlite3
from pathlib import Path

import pytest

from src.backup import part_import
from src.backup.merge import merge_corpus
from src.database import at_rest_state, segment_open, segment_write
from src.database.connect import have_driver
from tests.os_scope import scope_os
from tests.test_derived_carry import _BATCH_META, _backup, _schema

posix_only = pytest.mark.skipif(os.name != "posix", reason="segment files and inode checks (POSIX)")
needs_driver = pytest.mark.skipif(not have_driver(), reason="sqlcipher3 not installed")


@pytest.fixture()
def data(tmp_path, monkeypatch) -> Path:
    d = tmp_path / "OOS data"
    d.mkdir()
    (d / at_rest_state.RECORD_NAME).write_text(json.dumps({"version": 1, "stores": {}}), encoding="utf-8")
    monkeypatch.setenv("OO_DATA_DIR", str(d))
    monkeypatch.setenv("OO_CARRY_DERIVED", "1")
    monkeypatch.setattr(segment_open, "SEGMENT_WRITES_ENABLED", True)
    monkeypatch.setattr(segment_open, "_shared_is_encrypted", lambda: False)
    yield d
    segment_write._BULK_LOADING.clear()


@pytest.fixture(scope="module")
def backup(tmp_path_factory) -> Path:
    path = tmp_path_factory.mktemp("row1109") / "backup.db"
    _backup(path)
    return path


def _part_files(data: Path) -> list[Path]:
    folder = data / at_rest_state.SEGMENT_DIR
    return sorted(folder.glob("seg-*.db")) if folder.exists() else []


def _articles(path: Path) -> int:
    con = sqlite3.connect(path)
    try:
        return int(con.execute("SELECT count(*) FROM articles").fetchone()[0])
    finally:
        con.close()


@posix_only
@needs_driver
def test_a_plaintext_library_held_by_a_stdlib_connection_gets_no_part_and_says_why(data, backup, tmp_path, monkeypatch):
    """The shape the refusal exists for: the import's staged copy keyed (R829 A2 keys it on a plaintext install too), the
    live main file plaintext and held open by a standard-library connection, as the app's own pool holds it. Phase 1
    binds nothing for a part and says why; phase 2, even handed ids, opens nothing on the main file and writes nothing."""
    from src.backup import staged_key
    from src.database import connect as connect_mod

    main = data / "open_omniscience.db"
    _schema(main)
    staged = tmp_path / "staged.db"
    shutil.copyfile(backup, staged)
    staged_key.seal_plaintext(staged)
    monkeypatch.setattr("src.backup.sqlite_backup.live_db_path", lambda: main)  # phase 1 reads THIS test's main file
    held = sqlite3.connect(main)  # the app's own stdlib connection to the live main file
    held.execute("BEGIN")
    held.execute("SELECT count(*) FROM articles").fetchone()  # a read transaction: it holds the file's shared lock
    try:
        assert staged_key.is_keyed(staged)
        working = main.with_name("part-working.db")
        shutil.copyfile(main, working)
        sink: dict = {}
        counts, batch_id = merge_corpus(staged, working, _BATCH_META, library_part=sink)
        plan = counts["_library_part"]
        assert plan["on"] is True and plan["reason"] == part_import.NOT_ENCRYPTED, plan
        assert not sink.get("ids"), "an unencrypted library bound an article for a part"
        assert _articles(working) == _articles(backup), "every article must go into the main file the normal way"

        opened: list[tuple] = []
        real = connect_mod.connect

        def spy(path, *a, **kw):
            opened.append((Path(path), kw.get("sqlcipher_host")))
            return real(path, *a, **kw)

        monkeypatch.setattr(connect_mod, "connect", spy)
        before = main.read_bytes()
        report = part_import.load_library_parts(
            staged, {"ids": [1, 2, 3], "source_map": {}}, batch_id=int(batch_id), main_path=main
        )
        assert report["refused"] is True and report["loaded"] == 0 and report["not_imported"] == 3, report
        # Phase 2's articles were already left out of the main file: its words say they were not imported, never "main file".
        assert report["not_imported_reason"] == part_import.LOAD_REFUSED[part_import.NOT_ENCRYPTED]
        assert not opened, f"a refused load opened {opened}"
        assert main.read_bytes() == before, "a refused load wrote to the main file"
        assert not _part_files(data)
    finally:
        held.rollback()
        held.close()
        staged_key.forget(staged)


def test_the_guard_reads_the_file_never_a_setting(tmp_path, monkeypatch):
    from src.database import encrypt_segments, encrypt_tool

    plain = tmp_path / "plain.db"
    sqlite3.connect(plain).execute("CREATE TABLE t (x)").connection.close()
    assert part_import.parts_refusal(plain) == part_import.NOT_ENCRYPTED
    assert part_import.parts_refusal(tmp_path / "missing.db") == part_import.NOT_ENCRYPTED
    # A setting that says "encrypted" changes nothing: the app's own flag is not asked.
    monkeypatch.setattr(segment_open, "_shared_is_encrypted", lambda: True)
    assert part_import.parts_refusal(plain) == part_import.NOT_ENCRYPTED

    import src.database.connect as connect_mod

    monkeypatch.setattr(connect_mod, "is_encrypted_file", lambda p: True)
    monkeypatch.setattr(encrypt_segments, "plaintext_parts", lambda main: [])
    assert part_import.parts_refusal(plain) is None
    monkeypatch.setattr(encrypt_segments, "plaintext_parts", lambda main: ["corpus:seg-1"])
    assert part_import.parts_refusal(plain) == part_import.ENCRYPTION_UNFINISHED
    monkeypatch.setattr(encrypt_segments, "plaintext_parts", lambda main: [])
    # Another store's export beside an encrypted main file changes nothing about how the main file opens: allowed.
    monkeypatch.setattr(encrypt_tool, "export_running", lambda: True)
    assert part_import.parts_refusal(plain) is None
    monkeypatch.setattr(connect_mod, "is_encrypted_file", lambda p: False)
    assert part_import.parts_refusal(plain) == part_import.ENCRYPTING  # the library's own export: its header still plaintext

    def cannot_tell():
        raise RuntimeError("cannot tell")

    monkeypatch.setattr(encrypt_tool, "export_running", cannot_tell)
    assert part_import.parts_refusal(plain) == part_import.NOT_ENCRYPTED
    monkeypatch.setattr(encrypt_tool, "export_running", lambda: False)

    monkeypatch.setattr(connect_mod, "is_encrypted_file", lambda p: True)
    monkeypatch.setenv("OO_DATA_DIR", str(tmp_path))  # the folder the app opens the parts from (row 1619)
    folder = plain.parent / at_rest_state.SEGMENT_DIR
    folder.mkdir()
    real_listdir = os.listdir

    def unlistable(path="."):
        if Path(path) == folder:
            raise PermissionError("not listable")
        return real_listdir(path)

    from src.database import encrypt_segments

    scope_os(monkeypatch, encrypt_segments, listdir=unlistable)
    assert part_import.parts_refusal(plain) == part_import.ENCRYPTION_UNFINISHED
    scope_os(monkeypatch, encrypt_segments, listdir=real_listdir)

    def boom(_p):
        raise OSError("unreadable")

    monkeypatch.setattr(connect_mod, "is_encrypted_file", boom)
    assert part_import.parts_refusal(plain) == part_import.NOT_ENCRYPTED


@needs_driver
def test_an_encrypted_main_file_with_no_part_left_plaintext_is_allowed(tmp_path, monkeypatch):
    from src.database.connect import connect, is_encrypted_file

    main = tmp_path / "open_omniscience.db"
    con = connect(main, key="row-1109 test passphrase")
    con.execute("CREATE TABLE t (x)")
    con.commit()
    con.close()
    assert is_encrypted_file(main) is True
    assert part_import.parts_refusal(main) is None


@posix_only
def test_a_load_refused_after_the_merge_allowed_it_says_not_imported_and_keeps_the_owed_record(data, backup, monkeypatch):
    """The order the release line describes: phase 1 allowed (the library looked encrypted then), the library changed, phase
    2 refused. Nothing is opened for the load; the report says the articles were not imported; the owed record phase 1 wrote
    (now in the live main file) keeps its count, so the batch to import again is still named after the report is gone."""
    from src.database import connect as connect_mod

    main = data / "open_omniscience.db"
    _schema(main)
    monkeypatch.setattr("src.backup.sqlite_backup.live_db_path", lambda: main)
    real = segment_open.start_in_background
    monkeypatch.setattr(segment_open, "start_in_background", lambda factory=None: real(
        factory or (lambda: sqlite3.connect(main, isolation_level=None, check_same_thread=False))))
    try:
        monkeypatch.setattr(part_import, "parts_refusal", lambda m: None)  # phase 1: allowed
        working = main.with_name("part-working.db")
        shutil.copyfile(main, working)
        sink: dict = {}
        _counts, batch_id = merge_corpus(backup, working, _BATCH_META, library_part=sink)
        os.replace(working, main)
        assert sink["ids"]
        monkeypatch.setattr(part_import, "parts_refusal", lambda m: part_import.NOT_ENCRYPTED)  # the library changed
        opened: list[Path] = []
        real_connect = connect_mod.connect
        monkeypatch.setattr(connect_mod, "connect", lambda path, *a, **kw: (opened.append(Path(path)), real_connect(path, *a, **kw))[1])
        report = part_import.load_library_parts(backup, sink, batch_id=int(batch_id), main_path=main)
        assert not opened
        assert report["refused"] is True and report["loaded"] == 0 and report["not_imported"] == len(sink["ids"])
        assert report["not_imported_reason"] == part_import.LOAD_REFUSED[part_import.NOT_ENCRYPTED]
        con = sqlite3.connect(main)
        try:
            owed = part_import.owed_part_imports(con)
        finally:
            con.close()
        assert [o["batch"] for o in owed] == [int(batch_id)] and owed[0]["articles"] == len(sink["ids"]), owed
        assert not _part_files(data)
    finally:
        assert segment_open.wait_started(30)
        segment_open.close_all()


_KEY = "row-1109 encrypted library"


@posix_only
@needs_driver
def test_an_encrypted_library_takes_a_keyed_staged_copy_into_a_part_with_no_mixed_open(data, backup, tmp_path, monkeypatch):
    """The configuration parts are written in from now on, end to end with the guard live: an encrypted main file and the
    import's keyed staged copy reach an encrypted part, with no connect() of a PLAINTEXT file through the encrypting driver
    on the way (the spy records any; this proves the allowed path works, the refusal tests above prove the guard)."""
    from src.backup import staged_key
    from src.database import connect as connect_mod
    from src.database.encrypt_tool import encrypt_database

    main = data / "open_omniscience.db"
    _schema(main)
    previous = connect_mod.get_passphrase()
    connect_mod.set_passphrase(_KEY)
    staged = tmp_path / "staged.db"
    real_start = segment_open.start_in_background
    try:
        encrypt_database(main, _KEY)
        assert connect_mod.is_encrypted_file(main) is True
        monkeypatch.setattr("src.backup.sqlite_backup.live_db_path", lambda: main)
        monkeypatch.setattr("src.api.unlock.main_db_path", lambda: main)
        monkeypatch.setattr(segment_open, "_shared_is_encrypted", lambda: True)
        monkeypatch.setattr(segment_open, "start_in_background", lambda factory=None: real_start(
            factory or (lambda: connect_mod.connect(main, check_same_thread=False))))
        shutil.copyfile(backup, staged)
        staged_key.seal_plaintext(staged)
        hosted: list[Path] = []
        real = connect_mod.connect

        def spy(path, *a, **kw):
            if kw.get("sqlcipher_host") and connect_mod.is_encrypted_file(Path(path)) is False:
                hosted.append(Path(path))  # a keyless encrypting open of a PLAINTEXT file (an encrypted one opens keyed)
            return real(path, *a, **kw)

        monkeypatch.setattr(connect_mod, "connect", spy)
        working = main.with_name("part-working.db")
        shutil.copyfile(main, working)
        sink: dict = {}
        _counts, batch_id = merge_corpus(staged, working, _BATCH_META, library_part=sink)
        os.replace(working, main)
        report = part_import.load_library_parts(staged, sink, batch_id=int(batch_id), main_path=main)
        assert sink["ids"] and report["loaded"] == len(sink["ids"]) and "error" not in report, report
        parts = _part_files(data)
        assert parts and all(connect_mod.is_encrypted_file(p) is True for p in parts)
        assert not hosted, f"a plaintext file was opened keyless through sqlcipher3: {hosted}"
    finally:
        assert segment_open.wait_started(30)
        segment_open.close_all()
        staged_key.forget(staged)
        connect_mod.set_passphrase(previous)


def _calls_in_order(func, first: str, then: tuple[str, ...]) -> None:
    """``first`` is called in ``func`` before every call named in ``then`` (by source position)."""
    tree = ast.parse(_dedent(func))
    calls = [(n.lineno, _name(n.func)) for n in ast.walk(tree) if isinstance(n, ast.Call)]
    at = [ln for ln, name in calls if name == first]
    assert at, f"{func.__name__} never asks {first}"
    for ln, name in calls:
        if name in then:
            assert min(at) < ln, f"{func.__name__} calls {name} before {first}"


def _dedent(func) -> str:
    import textwrap

    return textwrap.dedent(inspect.getsource(func))


def _name(node) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return ""


def test_one_guard_is_asked_before_any_part_is_planned_opened_or_written():
    """R1070 (5): the one guard, for every caller of the load and any future part builder. The load asks it before the
    main file's connections open; phase 1 before any article is bound; and the only builder of a part in ``src`` is the
    load (a new one must ask the guard too, and be added here)."""
    _calls_in_order(part_import.load_library_parts, "parts_refusal", ("_live_shared", "_reader", "shared_factory"))
    _calls_in_order(part_import.plan_library_part, "parts_refusal", ("_hashes_in_parts", "_note_owed", "_inc_has_table"))
    plan_src = _dedent(part_import.plan_library_part)
    assert plan_src.index("parts_refusal(") < plan_src.index("INSERT INTO temp.part_bound"), "an article is bound before the guard"
    src = Path(part_import.__file__).resolve().parents[1]
    builders = sorted(
        str(p.relative_to(src)) for p in src.rglob("*.py")
        if "open_bulk_load(" in p.read_text(encoding="utf-8") and p.name != "segment_write.py"
    )
    assert builders == [os.path.join("backup", "part_import.py")], builders
    # The other ways to build a part (``segment_write.open_writer`` / ``rollover``) have no caller outside their module
    # today; a new one must ask the guard too, and be added here.
    others = sorted(
        str(p.relative_to(src)) for p in src.rglob("*.py")
        if p.name != "segment_write.py"
        and any(w in p.read_text(encoding="utf-8") for w in ("open_writer(", "segment_write.rollover(", "rollover(shared"))
    )
    assert others == [], others
    callers = sorted(
        str(p.relative_to(src)) for p in src.rglob("*.py")
        if "load_library_parts(" in p.read_text(encoding="utf-8") and p.name != "part_import.py"
    )
    assert callers == [os.path.join("backup", "merge.py")], callers


def test_every_refusal_is_said_in_all_twelve_languages():
    folder = Path(part_import.__file__).resolve().parents[1] / "static" / "locales"
    for loc in ("ar", "bn", "de", "en", "es", "fr", "hi", "id", "ja", "pt", "ru", "zh"):
        table = json.loads((folder / f"{loc}.json").read_text(encoding="utf-8"))
        for words in (part_import.NOT_ENCRYPTED, part_import.ENCRYPTING, part_import.ENCRYPTION_UNFINISHED,
                      *part_import.LOAD_REFUSED.values()):
            assert table.get(words), f"{loc} lacks: {words}"


@pytest.mark.skipif(os.name == "nt", reason="fcntl locks are POSIX; Windows keeps its own read path")
def test_the_part_header_read_keeps_this_process_s_locks_on_the_part(tmp_path):
    """R789: the guard reads every part's header while ``segment_open`` may hold connections on the parts. A lock this
    process holds on a part must survive that read: another process still cannot take the part."""
    import subprocess
    import sys
    import textwrap

    from src.database import encrypt_segments

    part = tmp_path / "seg-1.db"
    holder = sqlite3.connect(part, isolation_level=None)
    try:
        holder.execute("CREATE TABLE t (x)")
        holder.execute("BEGIN IMMEDIATE")  # a RESERVED lock, held through the read below
        holder.execute("INSERT INTO t VALUES (1)")
        assert encrypt_segments._may_be_plaintext(part) is True  # a plaintext header: may be plaintext
        taker = textwrap.dedent(
            """
            import sqlite3, sys
            c = sqlite3.connect(sys.argv[1], timeout=0.2, isolation_level=None)
            try:
                c.execute("BEGIN IMMEDIATE")
                print("TOOK")
            except sqlite3.OperationalError:
                print("REFUSED")
            """
        )
        out = subprocess.run([sys.executable, "-c", taker, str(part)], capture_output=True, text=True, timeout=60)
        assert out.stdout.strip() == "REFUSED", out.stdout + out.stderr
    finally:
        holder.execute("ROLLBACK")
        holder.close()


def test_an_at_rest_record_that_cannot_be_read_is_not_shown_free_of_pins(tmp_path):
    """The pins of an unreadable record cannot be told: the guard refuses rather than reading them as none."""
    from src.database import encrypt_segments

    main = tmp_path / "open_omniscience.db"
    main.write_bytes(b"x" * 100)
    assert at_rest_state.plaintext_pins_readable(main) is True  # no record: nothing pinned
    record = tmp_path / at_rest_state.RECORD_NAME
    record.write_text("{not json", encoding="utf-8")
    assert at_rest_state.plaintext_pins_readable(main) is False
    assert encrypt_segments.parts_may_hold_plaintext(main) is True
    record.write_text(json.dumps({"version": 1, "stores": {}}), encoding="utf-8")
    assert at_rest_state.plaintext_pins_readable(main) is True
    assert encrypt_segments.parts_may_hold_plaintext(main) is False
