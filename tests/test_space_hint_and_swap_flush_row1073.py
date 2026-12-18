"""Row 1073 (audit D3-11): two store-durability faults on the restore path.

(a) A restore (or the volume backup itself) that ran out of room was told to "use the large-data/volume backup for a
    big corpus" -- advice that does not apply to the operation that failed. Only a single-file backup now gets it, and
    the page translates both sentences through their own keys.
(b) The restore's swap renamed the merged copy onto the live corpus and never flushed the folder, so a power cut right
    after a restore that reported success could bring the OLD corpus back under the name. The folder is now flushed
    after the rename; a failure to flush is logged and the restore stands (the rename already happened).
"""

from __future__ import annotations

import logging
import os
from pathlib import Path

import pytest

from tests.test_clickthrough_b13_leftovers import _run_server_text

_HINT = "or use the large-data/volume backup for a big corpus"


def _refusal(tmp_path: Path, **kw) -> str:
    from src.backup.artifact import BackupSpaceError, preflight_free_space

    with pytest.raises(BackupSpaceError) as err:
        preflight_free_space(tmp_path, 10**15, **kw)
    return str(err.value)


def test_a_restore_is_not_pointed_at_the_volume_backup(tmp_path):
    restore = _refusal(tmp_path, what="restore", suggest_volume=False)
    backup = _refusal(tmp_path, what="backup")
    assert _HINT not in restore, restore
    assert restore.endswith("Free up space or choose another location."), restore
    assert _HINT in backup, "a single-file backup keeps the hint: the volume backup does the same job"


def test_every_restore_and_volume_preflight_drops_the_hint():
    import ast

    root = Path(__file__).resolve().parents[1] / "src" / "backup"
    seen = []
    for p in root.glob("*.py"):
        for node in ast.walk(ast.parse(p.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "preflight_free_space":
                kws = {k.arg: k.value for k in node.keywords}
                what = kws.get("what")
                if isinstance(what, ast.Constant):
                    name = what.value
                elif isinstance(what, ast.BoolOp) and isinstance(what.values[-1], ast.Constant):
                    name = what.values[-1].value  # ``reserve_what or "restore staging"``
                else:
                    name = None
                if isinstance(name, str) and name.startswith(("restore", "volume backup")):
                    flag = kws.get("suggest_volume")
                    assert isinstance(flag, ast.Constant) and flag.value is False, f"{p.name}:{node.lineno} {name!r} keeps the hint"
                    seen.append(name)
    assert len(seen) >= 7, f"fewer restore/volume preflights than expected ({seen}) -- re-point this test"


def test_the_page_translates_both_sentences_through_their_own_keys(tmp_path):
    restore = "Restore failed: " + _refusal(tmp_path, what="restore", suggest_volume=False)
    backup = "Backup failed: " + _refusal(tmp_path, what="backup")
    r, b = _run_server_text([restore, backup], translate=True)
    assert "T[{what}" not in r and "T[" in r, r
    assert r.count("choose another location") == 1 and "large-data" not in r, r
    assert "large-data/volume backup" in b, b


def test_the_swap_flushes_the_corpus_folder_after_the_rename(tmp_path, monkeypatch):
    from src.backup import merge
    from src.safety import file_lock

    working = tmp_path / "merged.db"
    target = tmp_path / "corpus.db"
    working.write_bytes(b"new")
    target.write_bytes(b"old")
    order: list[str] = []
    real_replace = os.replace

    def replace(a, b):
        order.append("replace")
        real_replace(a, b)

    def flush(folder):
        order.append(f"flush {Path(folder).name}")
        return True

    from tests.os_scope import scope_os

    scope_os(monkeypatch, merge, replace=replace)  # R351: os.replace as merge sees it
    monkeypatch.setattr(file_lock, "flush_folder", flush)
    merge._replace_live_corpus(working, target, wait_s=1.0)
    assert target.read_bytes() == b"new"
    assert order == ["replace", f"flush {tmp_path.name}"], order


def test_a_failed_flush_is_logged_and_the_restore_stands(tmp_path, monkeypatch, caplog):
    from src.backup import merge
    from src.safety import file_lock

    working = tmp_path / "merged.db"
    target = tmp_path / "corpus.db"
    working.write_bytes(b"new")
    target.write_bytes(b"old")

    def flush(folder):
        raise OSError(5, "Input/output error")

    monkeypatch.setattr(file_lock, "flush_folder", flush)
    with caplog.at_level(logging.WARNING):
        merge._replace_live_corpus(working, target, wait_s=1.0)
    assert target.read_bytes() == b"new"
    assert any("could not be flushed after the swap" in r.getMessage() for r in caplog.records)
