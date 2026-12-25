"""Row 1238 (R1112): the panic wipe covers the app's log folder (``audit/``, rotated files included) with the same overwrite-and-remove
as the stores, lists it in its report, and names what it could not remove, never saying it is gone."""

from __future__ import annotations

import logging
import os
from pathlib import Path

import pytest

from src.database.connect import connect
from src.safety import crypto_erase
from tests.js_source_helper import function_body, read_static
from tests.os_scope import scope_os
from tests.test_erase_encryption_state_r819 import (
    _PW,
    GUARANTEE,
    _encrypted_db,
    _forget_evidence,
    _ident,
    _record,
    sqlcipher_only,
)

REPO = Path(__file__).resolve().parent.parent

MARK = b"zebrafinch-hidden-1238"


def _logs(tmp_path: Path) -> Path:
    audit = tmp_path / "audit"
    audit.mkdir()
    for name in ("api.log", "api.log.1", "api.log.5", "duckduckgo.log", ".api-log-query-text-removed.json", "api.log.lock"):
        (audit / name).write_bytes(b"2026-12-01 10:00:00 - api - INFO - Search request: query=" + MARK + b"\n")
    return audit


def _data(tmp_path: Path) -> Path:
    data = tmp_path / "data"
    data.mkdir()
    (data / "note.txt").write_bytes(b"x")
    return data


def test_every_log_file_is_overwritten_and_removed(tmp_path: Path, monkeypatch):
    audit = _logs(tmp_path)
    written: list[str] = []
    real = crypto_erase._overwrite

    def spy(path, **kw):
        written.append(Path(path).name)
        return real(path, **kw)

    monkeypatch.setattr(crypto_erase, "_overwrite", spy)
    report = crypto_erase.quick_crypto_erase(confirm=True, data_dir=_data(tmp_path), audit_dir=audit)
    assert report["audit_logs"] == {"folder": "audit", "path": str(audit), "seen": 6, "overwritten": 6, "removed_not_overwritten": [], "left": [],
                                    "kept": []}
    assert {"api.log", "api.log.1", "api.log.5", "duckduckgo.log"} <= set(written)  # overwritten before removal
    assert audit.is_dir() and list(audit.iterdir()) == []  # the folder stays (the app makes it at its next start), empty
    assert report["files_seen"] == 0 == report["files_wiped"]  # the data folder's count only: the logs have their own line


def test_an_explicit_data_folder_alone_never_reaches_the_real_logs(tmp_path: Path, monkeypatch):
    called: list = []
    monkeypatch.setattr(crypto_erase, "_erase_audit_logs", lambda *a, **k: called.append(a))
    report = crypto_erase.quick_crypto_erase(confirm=True, data_dir=_data(tmp_path))
    assert report["audit_logs"] is None and called == []


def test_the_default_store_reaches_the_app_log_folder(monkeypatch, tmp_path: Path):
    """End to end (round 4 Opus read): a default-store erase (``data_dir`` None, as the page and both command-line wipes call it)
    erases the log folder the app logs into, worked out without making it."""
    import src.utils.logging_config as lc
    from src.database.connect import set_passphrase

    assert crypto_erase._default_audit_dir().resolve() == Path(lc.AUDIT_DIR).resolve()  # the folder the handlers write to
    data = tmp_path / "data"
    data.mkdir()
    monkeypatch.setattr(crypto_erase, "_resolve", lambda dd: {
        "base": data, "main_db": data / "open_omniscience.db", "keys_dir": data / "keys", "store_dir": data,
        "custody_db": data / "custody_log.db", "anchors_db": data / "anchors.db"})
    (data / "settings.json").write_text("{}", encoding="utf-8")
    audit = _logs(tmp_path)
    monkeypatch.setattr(lc, "AUDIT_DIR", audit)  # the folder the handlers were placed in, whatever the environment says now
    monkeypatch.setenv("OO_AUDIT_DIR", str(tmp_path / "elsewhere"))
    (tmp_path / "earlier").mkdir()  # never the worker's own folder (other tests write into it), nor this one (it would pass alone)
    monkeypatch.setenv("OO_AUDIT_EARLIER_DIR", str(tmp_path / "earlier"))
    try:
        report = crypto_erase.quick_crypto_erase(confirm=True)  # data_dir=None
    finally:
        set_passphrase(None)
    assert report["audit_logs"]["overwritten"] == 6 and report["audit_logs"]["left"] == []
    assert not (audit / "api.log").exists()


def test_the_logs_earlier_versions_left_in_the_install_folder_go_too(monkeypatch, tmp_path: Path):
    """Round 7 security read: with the logs moved (``OO_AUDIT_DIR``), the install folder's ``audit/`` (where 0.2.0 to 0.6.0 wrote
    search text) is erased too and folded into the same report by full path; one that cannot be erased keeps the result unclean."""
    import src.utils.logging_config as lc
    from src.database.connect import set_passphrase

    data = tmp_path / "data"
    data.mkdir()
    monkeypatch.setattr(crypto_erase, "_resolve", lambda dd: {
        "base": data, "main_db": data / "open_omniscience.db", "keys_dir": data / "keys", "store_dir": data,
        "custody_db": data / "custody_log.db", "anchors_db": data / "anchors.db"})
    (data / "settings.json").write_text("{}", encoding="utf-8")
    now = _logs(tmp_path)
    old = tmp_path / "install" / "audit"
    old.mkdir(parents=True)
    (old / "api.log.1").write_bytes(MARK)
    (old / "thesis.docx").write_bytes(MARK)
    monkeypatch.setattr(lc, "AUDIT_DIR", now)
    monkeypatch.setenv("OO_AUDIT_EARLIER_DIR", str(old))
    try:
        report = crypto_erase.quick_crypto_erase(confirm=True)
    finally:
        set_passphrase(None)
    a = report["audit_logs"]
    assert a["overwritten"] == 7 and a["left"] == [] and a["kept"] == [str(old / "thesis.docx")], a
    assert not (old / "api.log.1").exists() and (old / "thesis.docx").read_bytes() == MARK
    real = crypto_erase._erase_audit_logs  # the earlier folder not erased: named among what is left, by its full path
    monkeypatch.setattr(crypto_erase, "_erase_audit_logs", lambda d, *x, **k: crypto_erase._audit_not_reached(d, "test")
                        if Path(d) == old else real(d, *x, **k))
    folded = crypto_erase._erase_earlier_audit_folder(dict(a, left=[]), now, _stub_track, None, data, True)
    assert folded["left"] == [str(old)]


def test_the_earlier_folder_is_said_when_the_first_was_not_erased(tmp_path: Path, monkeypatch):
    """Round 8 reads: with the first folder refused (or a link), what the install folder's earlier audit/ left is still said, on the
    command line and both pages, never hidden behind the first folder's "not erased" line."""
    old = tmp_path / "install" / "audit"
    old.mkdir(parents=True)
    (old / "api.log.1").write_bytes(MARK)
    (tmp_path / "elsewhere").mkdir()
    (old / "api.log.2").symlink_to(tmp_path / "elsewhere" / "x")
    monkeypatch.setenv("OO_AUDIT_EARLIER_DIR", str(old))
    real = crypto_erase._erase_audit_logs
    monkeypatch.setattr(crypto_erase, "_erase_audit_logs", lambda d, t, *x, **k: real(
        d, (lambda p, **kk: (True, False, False)) if Path(d) == old else t, *x, **k))  # the earlier one's file cannot be removed
    first = crypto_erase._audit_not_reached(tmp_path / "now", "it holds the data folder")
    folded = crypto_erase._erase_earlier_audit_folder(first, tmp_path / "now", _stub_track, None, tmp_path / "data", False)
    line = crypto_erase.audit_logs_sentence({"audit_logs": folded})
    assert "was not erased" in line and str(old / "api.log.1") in line and str(old / "api.log.2") in line, line
    for page in (read_static("app-backup.js"), read_static("unlock.js")):
        assert 'x !== "."' in page  # the lists are said on the pages too, the folder itself not repeated as "."


def test_a_first_folder_that_links_to_the_earlier_one_never_skips_it(tmp_path: Path, monkeypatch):
    """Round 9 read: a first folder that was not erased (here a link to the install folder's audit/) never stands for the earlier
    one, which is then gone through on its own."""
    old = tmp_path / "install" / "audit"
    old.mkdir(parents=True)
    (old / "api.log.1").write_bytes(MARK)
    now = tmp_path / "now"
    now.symlink_to(old, target_is_directory=True)
    monkeypatch.setenv("OO_AUDIT_EARLIER_DIR", str(old))
    first = crypto_erase._erase_audit_logs(now, _stub_track, None)
    assert first["not_erased"] == "a link or not a folder"
    folded = crypto_erase._erase_earlier_audit_folder(first, now, _stub_track, None, tmp_path / "data", False)
    assert folded["overwritten"] == 1 and not (old / "api.log.1").exists()


def test_a_linked_log_folder_is_named_and_its_handlers_released(tmp_path: Path):
    """Round 7 reads: an ``audit`` that is a link is never followed: named as not erased (remove by hand), and the app's handlers
    writing through it stop."""
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "audit"
    link.symlink_to(real, target_is_directory=True)
    lg = logging.getLogger("oo-test-1238-link")
    h = logging.FileHandler(link / "api.log", encoding="utf-8")
    lg.addHandler(h)
    try:
        a = crypto_erase._erase_audit_logs(link, _stub_track, None)
        assert a["not_erased"] == "a link or not a folder" and a["left"] == ["."]
        assert h not in lg.handlers
    finally:
        lg.removeHandler(h)
        h.close()


def test_only_handlers_writing_straight_into_the_folder_are_released(tmp_path: Path):
    audit = tmp_path / "audit"
    (audit / "sub").mkdir(parents=True)
    lg = logging.getLogger("oo-test-1238-sub")
    top = logging.FileHandler(audit / "api.log", encoding="utf-8")
    deep = logging.FileHandler(audit / "sub" / "x.log", encoding="utf-8")
    lg.addHandler(top)
    lg.addHandler(deep)
    try:
        assert crypto_erase._release_audit_handlers(audit) == 1
        assert top not in lg.handlers and deep in lg.handlers
    finally:
        for h in (top, deep):
            lg.removeHandler(h)
            h.close()


def test_the_erase_decides_the_whole_folder_on_the_folder_it_holds(tmp_path: Path, monkeypatch):
    seen = []
    monkeypatch.setattr(crypto_erase, "_audit_dir_is_the_default", lambda d, held=None: seen.append(held) or False)
    audit = _logs(tmp_path)
    crypto_erase._erase_audit_logs(audit, _stub_track, None)
    st = os.stat(audit)
    assert seen == [(st.st_dev, st.st_ino)]


def test_the_command_line_wipe_says_the_log_folder(tmp_path: Path):
    """End to end: the drive-absent command-line wipe (a child process) erases the log files and says the folder's line."""
    import subprocess
    import sys

    from src.api import _panic_precheck
    from src.safety import data_volume

    data = tmp_path / "drive" / "OOS data"
    audit = _logs(tmp_path)
    env = {k: v for k, v in os.environ.items() if not k.startswith(("OO_", "DATABASE_URL"))}
    env.update({"OO_DATA_DIR": str(data), data_volume.ENV_ID: "a1b2c3d4e5f60718", "PYTHONPATH": os.getcwd(),
                "HOME": str(tmp_path / "home"), "OO_AUDIT_DIR": str(audit), "OO_AUDIT_EARLIER_DIR": str(audit)})
    run = subprocess.run([sys.executable, "-m", "src.api.main", "panic", "--yes"], env=env, capture_output=True, text=True,
                         timeout=180, cwd=os.getcwd())
    assert run.returncode == 2, run.stdout + run.stderr
    assert f"The app's log folder ({audit}): 6 of 6 files overwritten and removed." in run.stdout, run.stdout
    assert _panic_precheck.NOTHING_OUTSIDE not in run.stdout
    assert not (audit / "api.log").exists()


def test_the_suite_never_reaches_the_real_log_folder():
    """A test that wipes the default store (several do) must never overwrite the developer's real logs: the suite's own folder."""
    import src.utils.logging_config as lc

    assert os.environ.get("OO_AUDIT_DIR") and Path(lc.AUDIT_DIR) == Path(os.environ["OO_AUDIT_DIR"])
    assert Path(lc.AUDIT_DIR).resolve() != (REPO / "audit").resolve()
    assert not Path(lc.AUDIT_DIR).resolve().is_relative_to(Path(os.environ["OO_DATA_DIR"]).resolve())


def test_the_log_step_runs_after_the_passphrase_and_never_stops_the_wipe(tmp_path: Path, monkeypatch):
    import inspect

    src = inspect.getsource(crypto_erase._quick_crypto_erase)
    assert src.index("set_passphrase(None)") < src.index("_erase_audit_logs(") < src.index("# 6) Overwrite + unlink everything else")

    def boom(*a, **k):
        raise RuntimeError("dictionary changed size during iteration")

    audit = _logs(tmp_path)
    monkeypatch.setattr(crypto_erase, "_erase_audit_logs", boom)
    report = crypto_erase.quick_crypto_erase(confirm=True, data_dir=_data(tmp_path), audit_dir=audit)
    assert report["audit_logs"]["left"] == ["."] and report["audit_logs"]["not_erased"]  # named as not erased, never said gone
    assert report["audit_logs"]["overwritten"] == 0 and (audit / "api.log").exists()


@pytest.mark.skipif(os.name == "nt", reason="POSIX links")
def test_a_link_is_never_written_through_and_is_said(tmp_path: Path):
    audit = _logs(tmp_path)
    outside = tmp_path / "outside.log"
    outside.write_bytes(MARK)
    (audit / "api.log.2").symlink_to(outside)
    report = crypto_erase.quick_crypto_erase(confirm=True, data_dir=_data(tmp_path), audit_dir=audit)
    assert outside.read_bytes() == MARK  # its target is never written
    a = report["audit_logs"]
    assert a["removed_not_overwritten"] == ["api.log.2"] and a["left"] == [] and a["overwritten"] == 6  # the link removed, said
    assert str(audit / "api.log.2") not in report["overwrite_failures"]  # never counted as a failed write of the data folder
    assert "Removed but not overwritten in full" in crypto_erase.audit_logs_sentence(report)


def test_what_is_not_the_apps_is_left_untouched_and_named_apart(tmp_path: Path):
    audit = _logs(tmp_path)
    for name in ("my-thesis.docx", "build.log", "server.log.2", "auth.log.lock", "test.log", "api.log.42"):  # look like logs
        (audit / name).write_bytes(MARK)
    (audit / "old").mkdir()
    (audit / "old" / "kept.log").write_bytes(MARK)
    report = crypto_erase.quick_crypto_erase(confirm=True, data_dir=_data(tmp_path), audit_dir=audit)
    for name in ("my-thesis.docx", "build.log", "server.log.2", "auth.log.lock", "test.log", "api.log.42", "old/kept.log"):
        assert (audit / name).read_bytes() == MARK
    a = report["audit_logs"]
    assert a["kept"] == ["api.log.42", "auth.log.lock", "build.log", "my-thesis.docx", "old", "server.log.2", "test.log"]
    assert a["left"] == []
    assert a["overwritten"] == 6
    assert crypto_erase.audit_logs_sentence(report).endswith("Not the app's, left untouched: api.log.42, auth.log.lock, build.log, "
                                                             "my-thesis.docx, old, server.log.2, test.log.")


def test_the_apps_own_folder_is_erased_whole(tmp_path: Path):
    """In the app's own log folder (no OO_AUDIT_DIR) every file is the app's: a copy such as api.log.bak goes too; a folder stays."""
    audit = _logs(tmp_path)
    for name in ("api.log.bak", "notes.txt"):
        (audit / name).write_bytes(MARK)
    (audit / "old").mkdir()
    a = crypto_erase._erase_audit_logs(audit, lambda p, **k: (True, True, _gone(p, k.get("at"))), None, whole=True)
    assert a["overwritten"] == 8 and a["kept"] == ["old"] and a["left"] == []
    assert not crypto_erase._audit_dir_is_the_default(audit)  # an OO_AUDIT_DIR folder is never taken whole


def _stub_track(p: Path, **k):
    return (True, True, _gone(p, k.get("at")))


def _gone(p: Path, at) -> bool:
    if at is not None:
        os.unlink(at.name, dir_fd=at.dfd)
    else:
        os.unlink(p)
    return True


def test_a_control_character_in_a_name_never_reaches_the_terminal():
    bad = {"audit_logs": {"folder": "a\x1b[2Jb", "path": "/tmp/a\x1b[2Jb", "not_erased": "x\x07", "left": ["."]}}
    assert "\x1b" not in crypto_erase.audit_logs_sentence(bad) and "\x07" not in crypto_erase.audit_logs_sentence(bad)
    done = {"audit_logs": {"folder": "a\x1b[2Jb", "path": "/tmp/a\x1b[2Jb", "seen": 1, "overwritten": 1, "left": [], "kept": []}}
    assert crypto_erase.audit_logs_sentence(done).startswith("The app's log folder (/tmp/a?[2Jb): 1 of 1")
    rep = {"audit_logs": {"folder": "audit", "seen": 0, "overwritten": 0, "removed_not_overwritten": [], "left": [],
                          "kept": ["evil\x1b[2Jname", *[f"f{i}" for i in range(30)]]}}
    line = crypto_erase.audit_logs_sentence(rep)
    assert "\x1b" not in line and "evil?[2Jname" in line and "and 11 more" in line


def test_every_log_the_app_sets_up_is_on_the_erase_list():
    """The wipe erases only the app's own log names: every ``setup_logging`` call in ``src`` names one of them (read with ``ast``, a
    keyword argument and an explicit ``log_file`` included)."""
    import ast

    from src.utils.logging_config import APP_LOG_FILES

    files = set()
    for f in (REPO / "src").rglob("*.py"):
        for node in ast.walk(ast.parse(f.read_text(encoding="utf-8"))):
            if not (isinstance(node, ast.Call) and getattr(node.func, "id", getattr(node.func, "attr", None)) == "setup_logging"):
                continue
            args = {"name": node.args[0] if node.args else None, "log_file": node.args[1] if len(node.args) > 1 else None}
            args.update({k.arg: k.value for k in node.keywords if k.arg in args})
            given = args["log_file"] if args["log_file"] is not None else args["name"]
            assert isinstance(given, ast.Constant) and isinstance(given.value, str), f"{f}:{node.lineno} not a literal name"
            name = given.value if args["log_file"] is not None else given.value + ".log"
            if f.name == "logging_config.py" and name == "test.log":
                continue  # the module's own __main__ demo, never run by the app
            files.add(name)
    assert files and files <= set(APP_LOG_FILES), files - set(APP_LOG_FILES)


@sqlcipher_only
@pytest.mark.parametrize("leftover", [False, True, "unwritten"])
def test_a_log_left_keeps_the_closing_guarantee_off_the_limit(tmp_path: Path, monkeypatch, leftover):
    data = tmp_path / "data"
    data.mkdir()
    # Row 1284: the store sits OUTSIDE the data folder (as r819's twin), so the keyed handle Windows needs as evidence (below) never
    # keeps the data folder from being removed, which would drop the guarantee for the store's sake, not the logs'.
    main = tmp_path / "internal" / crypto_erase._MAIN_DB
    _encrypted_db(main)
    _forget_evidence()
    _record(main.parent, _ident(main))
    real_resolve = crypto_erase._resolve
    monkeypatch.setattr(crypto_erase, "_resolve", lambda d: {**real_resolve(d), "main_db": main})
    audit = tmp_path / "audit"
    audit.mkdir()
    (audit / "api.log").write_bytes(MARK)
    (audit / "mine.txt").write_bytes(MARK)  # not the app's: never against the guarantee
    if leftover == "unwritten":  # removed but not written in full: a link with an app name
        (audit / "api.log.1").symlink_to(audit / "mine.txt")
    elif leftover:  # a log the erase could not remove (nothing else short in this erase, so only the log can drop the guarantee)
        (audit / "api.log.1").write_bytes(MARK)
        real = crypto_erase._audit_erase_name
        monkeypatch.setattr(crypto_erase, "_audit_erase_name", lambda d, n, *a: None if n == "api.log.1" else real(d, n, *a))
    # Row 1284: the evidence that the store is encrypted is, on Windows, a keyed handle still open on it when the erase asks (row
    # 594), as the app's pool holds the library until the erase closes it; POSIX keeps it past the close (R789). Without it Windows
    # answers "could not be determined", which is the store's question, not the logs' this test is about.
    held = connect(main, key=_PW)
    if os.name != "nt":
        held.close()
    # Row 1283 (CI run 51330501015): the erase's own limit is read as it stands BEFORE the holder check. On Windows that check
    # always answers "unknown" (no lock probe, no file kept: R805), so the final limit never carries the closing guarantee there,
    # whatever the logs; the logs' part of the guarantee is what this test is about, and it is decided before that check.
    before: dict = {}
    real_finish = crypto_erase.finish_holder_check

    def _finish(report, generation):
        before["limit"] = report.get("limit", "")
        return real_finish(report, generation)

    monkeypatch.setattr(crypto_erase, "finish_holder_check", _finish)
    try:
        report = crypto_erase.quick_crypto_erase(confirm=True, data_dir=data, audit_dir=audit)
    finally:
        held.close()
    assert report["encrypted_corpus"] is True
    assert report["audit_logs"]["left"] == (["api.log.1"] if leftover is True else []) and report["audit_logs"]["kept"] == ["mine.txt"]
    assert report["audit_logs"]["removed_not_overwritten"] == (["api.log.1"] if leftover == "unwritten" else [])
    assert (GUARANTEE in before["limit"]) is (not leftover), (report["audit_logs"], before["limit"])
    if os.name == "nt":
        assert GUARANTEE not in report["limit"], report["limit"]  # R805: never given on Windows
    else:
        assert (GUARANTEE in report["limit"]) is (not leftover), (report["audit_logs"], report["limit"])


def test_the_apps_own_folder_is_known_by_its_real_path_in_a_checkout(tmp_path: Path, monkeypatch):
    """Round 5 reads: the whole-folder rule is reached through its real detection (a checkout's own ``audit/``, through a link too,
    whatever ``OO_AUDIT_DIR`` says), and never in a wheel install's shared site-packages."""
    root = tmp_path / "checkout"
    (root / "src" / "safety").mkdir(parents=True)
    (root / "pyproject.toml").write_text("", encoding="utf-8")
    (root / ".git").mkdir()
    audit = root / "audit"
    audit.mkdir()
    for name in ("api.log", "api.log.bak", "notes.txt"):
        (audit / name).write_bytes(MARK)
    link = tmp_path / "via-link"
    link.symlink_to(root, target_is_directory=True)
    monkeypatch.setattr(crypto_erase, "_install_root", lambda: link)
    monkeypatch.setenv("OO_AUDIT_DIR", str(audit))  # the default path named by hand: still the app's own folder
    assert crypto_erase._audit_dir_is_the_default(audit) and crypto_erase._audit_dir_is_the_default(link / "audit")
    a = crypto_erase._erase_audit_logs(audit, _stub_track, None)
    assert a["overwritten"] == 3 and a["kept"] == [] and list(audit.iterdir()) == []
    (root / ".git").rmdir()  # a source copy without git, or site-packages on a wheel install: only the list goes
    for name in ("api.log", "api.log.bak"):
        (audit / name).write_bytes(MARK)
    assert not crypto_erase._audit_dir_is_the_default(audit)
    a = crypto_erase._erase_audit_logs(audit, _stub_track, None)
    assert a["overwritten"] == 1 and a["kept"] == ["api.log.bak"]


def test_a_linked_audit_folder_is_never_taken_whole(tmp_path: Path, monkeypatch):
    """Round 6 reads: a checkout whose ``audit`` is a link to a shared folder never makes that folder "the app's own", however the
    folder is named (``OO_AUDIT_DIR`` at the link's target): only the app's names go there, the rest is kept and named."""
    root = tmp_path / "checkout"
    (root / "src" / "safety").mkdir(parents=True)
    (root / ".git").mkdir()
    (root / "pyproject.toml").write_text("", encoding="utf-8")
    shared = tmp_path / "shared"
    shared.mkdir()
    for name in ("api.log", "other-tool.log", "thesis.docx"):
        (shared / name).write_bytes(MARK)
    (root / "audit").symlink_to(shared, target_is_directory=True)
    monkeypatch.setattr(crypto_erase, "_install_root", lambda: root)
    monkeypatch.setenv("OO_AUDIT_DIR", str(shared))
    assert not crypto_erase._audit_dir_is_the_default(shared)
    a = crypto_erase._erase_audit_logs(shared, _stub_track, None)
    assert a["overwritten"] == 1 and a["kept"] == ["other-tool.log", "thesis.docx"]
    assert (shared / "thesis.docx").read_bytes() == MARK


def test_a_folder_renamed_into_place_after_the_look_is_judged_by_the_one_held(tmp_path: Path, monkeypatch):
    """Round 6 security read: the whole-folder decision is taken on the folder the erase holds, never on a path looked at before."""
    root = tmp_path / "checkout"
    (root / "src" / "safety").mkdir(parents=True)
    (root / ".git").mkdir()
    (root / "pyproject.toml").write_text("", encoding="utf-8")
    (root / "audit").mkdir()
    other = tmp_path / "desktop"
    other.mkdir()
    monkeypatch.setattr(crypto_erase, "_install_root", lambda: root)
    held = (os.stat(other).st_dev, os.stat(other).st_ino)
    assert not crypto_erase._audit_dir_is_the_default(root / "audit", held)
    assert crypto_erase._audit_dir_is_the_default(root / "audit")


def test_the_rotations_follow_the_logging_setting(tmp_path: Path, monkeypatch):
    import src.utils.logging_config as lc

    assert crypto_erase._log_rotations() == lc.LOG_ROTATIONS
    own = crypto_erase._app_log_files()
    assert crypto_erase._is_app_log_name(f"api.log.{lc.LOG_ROTATIONS}", own)
    assert not crypto_erase._is_app_log_name(f"api.log.{lc.LOG_ROTATIONS + 1}", own)
    monkeypatch.setattr(lc, "LOG_ROTATIONS", 120)
    assert crypto_erase._is_app_log_name("api.log.110", own) and not crypto_erase._is_app_log_name("api.log.121", own)
    assert crypto_erase._is_app_log_name("custom-name.txt", own | {"custom-name.txt"})  # a listed name not ending .log: as itself


def test_a_log_folder_inside_an_app_only_data_folder_is_still_erased(tmp_path: Path):
    """Round 5 Opus read: a data folder that is not the app's own (a home, a drive) loses only the app's entries in step 6, so a
    checkout and its log folder inside it are erased by the log step, never refused as "reached by the data folder's erase"."""
    drive = tmp_path / "drive"
    drive.mkdir()
    (drive / "mythesis.docx").write_bytes(b"mine")
    (drive / "settings.json").write_text("{}", encoding="utf-8")
    audit = drive / "Open-Omniscience" / "audit"
    audit.mkdir(parents=True)
    (audit / "api.log").write_bytes(MARK)
    report = crypto_erase.quick_crypto_erase(confirm=True, data_dir=drive, audit_dir=audit)
    assert not report["audit_logs"].get("not_erased") and report["audit_logs"]["overwritten"] == 1, report["audit_logs"]
    assert not (audit / "api.log").exists() and (drive / "mythesis.docx").read_bytes() == b"mine"


def test_what_a_log_folder_in_an_app_only_data_folder_holds_besides_logs_stays_named(tmp_path: Path):
    drive = tmp_path / "drive"
    audit = drive / "Open-Omniscience" / "audit"
    audit.mkdir(parents=True)
    (audit / "chat-export.txt").write_bytes(MARK)  # the data folder's erase takes only the app's entries: this stays, so it is named
    a = crypto_erase._erase_audit_logs(audit, _stub_track, None, data_base=drive, data_whole=False)
    assert a["kept"] == ["chat-export.txt"]
    assert crypto_erase._erase_audit_logs(audit, _stub_track, None, data_base=drive, data_whole=True)["kept"] == []


def test_what_a_log_folder_in_the_data_folder_holds_besides_logs_is_left_to_the_data_folders_erase(tmp_path: Path):
    """Round 6 reads: a log folder inside a data folder the app owns is erased whole by step 6 after the log step, so the log step
    never calls its other entries "left untouched"."""
    data = tmp_path / "OOS data"
    data.mkdir()
    (data / "settings.json").write_text("{}", encoding="utf-8")
    audit = data / "audit"
    audit.mkdir()
    (audit / "api.log").write_bytes(MARK)
    (audit / "notes.txt").write_bytes(MARK)
    report = crypto_erase.quick_crypto_erase(confirm=True, data_dir=data, audit_dir=audit)
    assert report["audit_logs"]["kept"] == [] and report["audit_logs"]["overwritten"] == 1
    assert "left untouched" not in (crypto_erase.audit_logs_sentence(report) or "")


def test_no_home_folder_never_stops_the_log_erase(tmp_path: Path, monkeypatch):
    def no_home(cls):
        raise RuntimeError("Could not determine home directory.")

    monkeypatch.setattr(Path, "home", classmethod(no_home))
    audit = _logs(tmp_path)
    a = crypto_erase._erase_audit_logs(audit, _stub_track, None, data_base=_data(tmp_path))
    assert not a.get("not_erased") and a["overwritten"] == 6


@pytest.mark.parametrize("where", ["data", "data-parent", "home"])
def test_a_log_folder_that_is_not_the_apps_own_is_never_emptied(tmp_path: Path, monkeypatch, where):
    data = _data(tmp_path)
    folder = {"data": data, "data-parent": tmp_path, "home": tmp_path / "home"}[where]
    folder.mkdir(exist_ok=True)
    (folder / "api.log").write_bytes(MARK)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path / "home"))
    report = crypto_erase.quick_crypto_erase(confirm=True, data_dir=data, audit_dir=folder)
    a = report["audit_logs"]
    assert a["not_erased"] and a["left"] == ["."] and a["path"] == str(folder)
    assert "was not erased" in crypto_erase.audit_logs_sentence(report)
    if where != "data":  # the data folder itself is step 6's, with its own scope
        assert (folder / "api.log").read_bytes() == MARK


@pytest.mark.skipif(not crypto_erase._audit_by_handle(), reason="the walk by handle is POSIX")
def test_a_folder_swapped_after_it_was_looked_at_is_never_entered(tmp_path: Path, monkeypatch):
    audit = _logs(tmp_path)
    victim = tmp_path / "victim"
    victim.mkdir()
    (victim / "api.log").write_bytes(MARK)
    real_open = os.open
    swapped: list = []

    def swap(path, flags, *a, **k):  # the folder looked at, then swapped for another real folder just before it is opened
        if not swapped and not k.get("dir_fd") and Path(path) == audit:
            os.rename(audit, tmp_path / "audit-moved")
            os.rename(victim, audit)
            swapped.append(1)
        return real_open(path, flags, *a, **k)

    # Scoped to the module under test (R351): still the walk by handle, with ``open`` swapped.
    scope_os(monkeypatch, crypto_erase, supports_dir_fd=os.supports_dir_fd | {swap}, open=swap)
    report = crypto_erase.quick_crypto_erase(confirm=True, data_dir=_data(tmp_path), audit_dir=audit)
    assert swapped and (audit / "api.log").read_bytes() == MARK  # the folder now at the name is not the one looked at
    assert report["audit_logs"]["not_erased"]


@pytest.mark.skipif(not hasattr(os, "link") or os.name == "nt", reason="POSIX hard links")
def test_a_log_with_another_name_is_never_counted_as_overwritten(tmp_path: Path):
    audit = _logs(tmp_path)
    other = tmp_path / "elsewhere.log"
    other.write_bytes(MARK)
    os.link(other, audit / "api.log.3")
    report = crypto_erase.quick_crypto_erase(confirm=True, data_dir=_data(tmp_path), audit_dir=audit)
    a = report["audit_logs"]
    assert a["removed_not_overwritten"] == ["api.log.3"] and a["overwritten"] == 6 and a["seen"] == 7
    assert other.read_bytes() == MARK  # the other name keeps the content, and the report says so


def test_a_file_that_cannot_be_removed_is_named_never_claimed(tmp_path: Path, monkeypatch):
    audit = _logs(tmp_path)
    real_unlink, real_path_unlink = os.unlink, Path.unlink

    by_handle: list[str] = []

    def refuse(path, *a, **k):
        if os.path.basename(str(path)) == "api.log.1":
            by_handle.append(str(path))
            raise PermissionError("held open")
        return real_unlink(path, *a, **k)

    def refuse_path(self, *a, **k):
        if self.name == "api.log.1":
            raise PermissionError("held open")
        return real_path_unlink(self, *a, **k)

    # In supports_dir_fd too, so the erase still walks by handle and the refusal hits its os.unlink(name, dir_fd=...) (where the
    # platform walks by path, the Path.unlink patch below takes it).
    scope_os(monkeypatch, crypto_erase, unlink=refuse, supports_dir_fd=os.supports_dir_fd | {refuse})
    monkeypatch.setattr(Path, "unlink", refuse_path)
    report = crypto_erase.quick_crypto_erase(confirm=True, data_dir=_data(tmp_path), audit_dir=audit)
    assert report["audit_logs"]["left"] == ["api.log.1"]
    assert report["audit_logs"]["overwritten"] == report["audit_logs"]["seen"] - 1
    assert "not complete" in crypto_erase.audit_logs_sentence(report)
    assert MARK not in (audit / "api.log.1").read_bytes()  # overwritten all the same
    if os.unlink in os.supports_dir_fd:  # the walk by handle: its own unlink was the one refused
        assert by_handle == ["api.log.1"]


def test_the_apps_own_log_handlers_are_released_first(tmp_path: Path):
    audit = _logs(tmp_path)
    lg = logging.getLogger("row1238-test-handler")
    h = logging.FileHandler(audit / "api.log")
    lg.addHandler(h)
    try:
        crypto_erase.quick_crypto_erase(confirm=True, data_dir=_data(tmp_path), audit_dir=audit)
        assert h not in lg.handlers and h.stream is None
        h.handle(logging.makeLogRecord({"msg": "late record", "levelno": logging.ERROR}))  # a thread that had picked it up
        assert not (audit / "api.log").exists()  # writes nothing: the file is not made again
    finally:
        lg.handlers.clear()


def test_the_cli_sentence():
    rep = {"audit_logs": {"folder": "audit", "seen": 3, "overwritten": 3, "removed_not_overwritten": [], "left": []}}
    assert crypto_erase.audit_logs_sentence(rep) == "The app's log folder (audit): 3 of 3 files overwritten and removed."
    assert crypto_erase.audit_logs_sentence({"audit_logs": None}) is None
    empty = {"audit_logs": {"folder": "audit", "seen": 0, "overwritten": 0, "removed_not_overwritten": [], "left": []}}
    assert crypto_erase.audit_logs_sentence(empty) is None  # nothing there: nothing is said
    gone = {"audit_logs": crypto_erase._audit_not_reached(Path("/x/audit"), "the step failed")}
    where = os.path.abspath(Path("/x/audit"))  # row 1284: the full path, as the OS writes it (D:\\x\\audit on Windows)
    assert crypto_erase.audit_logs_sentence(gone) == (f"The app's log folder ({where}) was not erased (the step failed): remove the "
                                                      "log files in it by hand.")


def test_both_pages_show_the_log_folder_and_never_call_a_left_file_clean():
    backup = read_static("app-backup.js")
    assert "!auditLeft.length" in backup and "!auditUnwritten.length" in backup and "audit.overwritten" in backup
    assert "The app’s log folder ({folder}): {done} of {total} files overwritten and removed." in backup
    unlock = read_static("unlock.js")
    clean = function_body(unlock, "_eraseClean")
    assert "audit_logs.left" in clean and "audit_logs.removed_not_overwritten" in clean
    assert "The app’s log folder ({folder})" in function_body(unlock, "_lockPanicLines")
    for page in (backup, unlock):
        assert "audit.not_erased" in page and "The app’s log folder ({folder}) was not erased: remove the log files in it by hand." in page
    for page in (backup, unlock):
        assert "the keys and the app’s logs on this machine" in page


def test_every_test_child_that_drops_the_suite_variables_gets_a_log_folder_of_its_own():
    """A test that starts the app in a child with the ``OO_`` variables dropped would hand it the real ``audit/``, which the child's
    panic wipe then overwrites and removes: every such file gives the child a log folder of its own (row 1238, the Opus read)."""
    bad = []
    for f in sorted((REPO / "tests").glob("test_*.py")):
        text = f.read_text(encoding="utf-8")
        drops = 'startswith(("OO_"' in text or 'startswith("OO_"' in text
        given = text.count('env["OO_AUDIT_DIR"] =') + text.count('"OO_AUDIT_DIR":')
        earlier = text.count('env["OO_AUDIT_EARLIER_DIR"] =') + text.count('"OO_AUDIT_EARLIER_DIR":')
        if drops and ("panic" in text or "crypto_erase" in text) and (not given or earlier < given):
            bad.append(f.name)
    assert bad == []
