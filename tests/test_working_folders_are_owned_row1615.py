"""Row 1615: the temporary names the app makes in its data folder are names an erase knows as the app's.

The scan reads the ``tempfile`` calls and the two helpers around them; names made another way are fixed cases below.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
"""

from __future__ import annotations

import ast
import time
from pathlib import Path

import pytest

from src.safety import data_scope, leftovers
from src.safety.crypto_erase import quick_crypto_erase
from src.safety.data_scope import is_app_owned

_SRC = Path(__file__).resolve().parents[1] / "src"
#: Calls that make a temporary name, and where the prefix stands when it is not a keyword.
_MAKERS = {"mkdtemp": 1, "mkstemp": 1, "TemporaryDirectory": 1, "NamedTemporaryFile": 99, "scratch_file": 0, "make_restore_staging": 1}
#: Names made in a folder that is not the top of the data folder, with that folder. A new one goes on ``data_scope._PREFIXES``
#: unless it can never be made there.
_ELSEWHERE = {
    ".oo-env-": "beside oo.env, in the app's own folder (src/safety/data_location.py)",
    "volumes-build-": "in the diagnostics folder, which an erase removes whole (src/api/diagnostics/bundle.py)",
    "oo-keyword-parts-": "in the diagnostics folder or the system's temporary folder (src/api/diagnostics/keywords.py)",
    "oo-keyword-log-part-": "in the diagnostics folder or the system's temporary folder (src/analytics/keyword_log_export.py)",
    "oo-keyword-scan-": "in the diagnostics folder or the system's temporary folder (src/analytics/keyword_log_scan.py)",
    "oo-ephemeral-": "in the memory file system or the system's temporary folder; the folder is a whole temporary session, erased as one (src/safety/ephemeral.py)",
    ".oo-uninstall-": "in the system's temporary folder (src/safety/uninstall.py)",
}


def _string(node: ast.AST | None, consts: dict[str, str]) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Name):
        return consts.get(node.id)
    if isinstance(node, ast.JoinedStr):  # its fixed beginning
        first = node.values[0]
        return _string(first.value if isinstance(first, ast.FormattedValue) else first, consts)
    return None


def _made() -> dict[str, str]:
    """``prefix -> file:line`` of every temporary name made in ``src`` in a folder that is given (none given: the system's own)."""
    trees = {f: ast.parse(f.read_text(encoding="utf-8")) for f in _SRC.rglob("*.py")}
    consts: dict[str, str] = {}
    for tree in trees.values():
        for n in tree.body:
            target = n.targets[0] if isinstance(n, ast.Assign) else n.target if isinstance(n, ast.AnnAssign) else None
            if isinstance(target, ast.Name) and isinstance(n.value, ast.Constant) and isinstance(n.value.value, str):
                consts.setdefault(target.id, n.value.value)
    found: dict[str, str] = {}
    for f, tree in trees.items():
        for n in ast.walk(tree):
            if not isinstance(n, ast.Call):
                continue
            name = n.func.attr if isinstance(n.func, ast.Attribute) else n.func.id if isinstance(n.func, ast.Name) else ""
            if name not in _MAKERS:
                continue
            kw = {k.arg: k.value for k in n.keywords}
            if name not in ("scratch_file", "make_restore_staging") and "dir" not in kw:
                continue
            at = _MAKERS[name]
            given = kw.get("prefix") or (n.args[at] if len(n.args) > at else None)
            where = f"{f.relative_to(_SRC.parent).as_posix()}:{n.lineno}"
            if isinstance(given, ast.Name) and given.id == "prefix":
                continue  # a helper's own parameter: its callers are the ones counted (they are in _MAKERS)
            if given is None:
                assert name == "make_restore_staging", (where, "a temporary name with no prefix of the app's")
                given = ast.Constant(consts["RESTORE_STAGING_PREFIX"])
            prefix = _string(given, consts)
            assert prefix, (where, "its prefix cannot be read: give it as a constant")
            found[prefix] = where
    return found


def test_every_temporary_name_made_in_the_data_folder_is_the_app_s():
    made = _made()
    assert {".oo-snapshot-", ".oo-backup-", ".restore-", ".bak-build-", ".oo_scrub_"} <= set(made), "the scan stopped finding them"
    unknown = {p: w for p, w in made.items() if p not in _ELSEWHERE and not is_app_owned(p + "ab12cd34")}
    assert not unknown, f"add these to _PREFIXES (or _WORK_FOLDERS) in src/safety/data_scope.py: {unknown}"


def test_every_working_folder_the_leftovers_list_knows_is_owned():
    assert set(leftovers.FOLDERS) | set(leftovers.DEST_FOLDERS) <= set(data_scope._WORK_FOLDERS)
    for prefix in data_scope._WORK_FOLDERS:
        assert is_app_owned(prefix + "ab12cd34") and is_app_owned(prefix + "ab12cd34", shared=True), prefix


@pytest.mark.parametrize("name", [
    "import_queue.tmp", "search_reindex_job.tmp", "search_reindex_report.tmp", "keyword_fold_job.tmp", "keyword_fold_report.tmp",
    "collect_perf.jsonl.4711.140245.part", "reindex_job.json.0a1b2c3d.tmp", ".oo-linkprobe-0a1b2c3d", ".oo-linkprobe-0a1b2c3d.twin",
    ".merge-probe-4711", ".merge-probe-walk-4711", "app_settings.json.tmp", "app_settings.json.tmp.4711.140245",
])
def test_a_temporary_name_made_without_tempfile_is_owned_too(name):
    assert is_app_owned(name) and is_app_owned(name, shared=True)


@pytest.mark.parametrize("name", ["notes.tmp", "notes.json.0a1b2c3d.tmp", "film.mkv.1.2.part", "models.tmp", "runs.tmp", "volumes.tmp", "oo-snapshot-mine"])
def test_a_person_s_temporary_name_is_not_claimed(name):
    assert not is_app_owned(name, shared=True)


def test_every_writer_whose_temp_drops_the_json_is_listed():
    """Each ``with_suffix(".tmp")`` in ``src``: its names are in ``_SHORT_TEMPS``, or it writes outside the top of the data folder."""
    known = {"src/backup/import_queue.py", "src/database/fts_reindex.py", "src/analytics/keyword_fold.py",  # listed by name
             "src/safety/data_volume.py", "src/ai_layer/model_bench.py"}  # the state folder; the bench folder
    found = {f.relative_to(_SRC.parent).as_posix() for f in _SRC.rglob("*.py") if '.with_suffix(".tmp")' in f.read_text(encoding="utf-8")}
    assert found <= known, f"list the names in data_scope._SHORT_TEMPS: {found - known}"


def test_a_long_name_with_many_endings_is_read_at_once():
    began = time.perf_counter()
    assert not is_app_owned("notes" + ".tmp.1.1.part" * 200 + "x", shared=True)
    assert time.perf_counter() - began < 2


@pytest.mark.parametrize("prefix", data_scope._WORK_FOLDERS)
def test_a_wipe_of_a_folder_that_is_not_the_app_s_removes_it(tmp_path, monkeypatch, prefix):
    data = tmp_path / "shared"
    work = data / f"{prefix}ab12cd34"
    work.mkdir(parents=True)
    (data / "my-notes.txt").write_text("mine", encoding="utf-8")
    copy = work / "open_omniscience.db"
    copy.write_bytes(b"SQLite format 3\0" + b"READABLE" * 4096)
    monkeypatch.setenv("OO_DATA_DIR", str(data))
    assert data_scope.stores_in(data) == [work.name], "what a wipe that missed it says is left"
    report = quick_crypto_erase(confirm=True, data_dir=data)
    assert report["scope"] == "app-only", report["scope"]
    assert not work.exists() and (data / "my-notes.txt").read_text(encoding="utf-8") == "mine"
    assert work.name not in report["left_untouched"]
