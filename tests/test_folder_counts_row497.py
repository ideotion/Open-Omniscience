"""Row 497 (R861 a-c): the counts a folder restore and a folder verify report are the true counts.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

* the checksum-refused count is every refused file, past the named list's cap (the list stays capped);
* any checksum refusal makes the restore ``incomplete`` (R778: a refused file was not restored);
* a verify's "N more not shown" counts only problems of the listed kinds; malformed entries and a
  bad signature, which are never listed, are reported on their own.
"""

from __future__ import annotations

import json
from pathlib import Path

from src.backup import folder_backup as fb
from src.backup.folder_backup import (
    MANIFEST_NAME,
    BackupItem,
    restore_folder_backup,
    verify_folder_backup,
    write_folder_backup,
)


def _rel(i: int) -> str:
    # Row 621: a restore places only a real dump name, so each test file is a distinct wiki's dump.
    return f"d{i}wiki-latest-pages-articles.xml.bz2"


def _items(tmp: Path, n: int) -> list[BackupItem]:
    out = []
    for i in range(n):
        src = tmp / "live" / "wiki_dumps" / _rel(i)
        src.parent.mkdir(parents=True, exist_ok=True)
        src.write_bytes(b"A" * 64)
        out.append(BackupItem(category="wiki_dumps", rel=_rel(i), src=src, size=64))
    return out


def _rot_all(dest: Path, n: int) -> None:
    for i in range(n):
        (dest / "wiki_dumps" / _rel(i)).write_bytes(b"B" * 64)  # same size, other bytes


def test_the_refused_count_is_every_refused_file_past_the_list_cap(tmp_path, monkeypatch):
    monkeypatch.setattr(fb, "_PROBLEM_CAP", 2)
    dest, live = tmp_path / "drive", tmp_path / "restored"
    write_folder_backup(dest, _items(tmp_path, 5))
    _rot_all(dest, 5)
    out = restore_folder_backup(dest, categories=["wiki_dumps"], targets={"wiki_dumps": live})
    assert out["corrupt_refused"] == 5, "the count is the true count"
    assert len(out["corrupt"]) == 2, "only the named list is capped"
    assert out["restored"] == 0


def test_a_checksum_refusal_makes_the_restore_incomplete(tmp_path):
    dest, live = tmp_path / "drive", tmp_path / "restored"
    write_folder_backup(dest, _items(tmp_path, 2))
    (dest / "wiki_dumps" / _rel(0)).write_bytes(b"B" * 64)
    out = restore_folder_backup(dest, categories=["wiki_dumps"], targets={"wiki_dumps": live})
    assert out["corrupt_refused"] == 1 and out["restored"] == 1
    assert out["incomplete"] is True


def test_a_clean_restore_is_not_incomplete(tmp_path):
    """NEGATIVE SPACE: the flag must not fire on a restore that brought everything back."""
    dest, live = tmp_path / "drive", tmp_path / "restored"
    write_folder_backup(dest, _items(tmp_path, 2))
    out = restore_folder_backup(dest, categories=["wiki_dumps"], targets={"wiki_dumps": live})
    assert out["corrupt_refused"] == 0 and out["restored"] == 2
    assert out["incomplete"] is False


def _damage(dest: Path, *, malformed: int) -> None:
    m = json.loads((dest / MANIFEST_NAME).read_text(encoding="utf-8"))
    m["categories"]["wiki_dumps"].extend([42] * malformed)  # entries that are not entries
    m.pop("signature", None)
    (dest / MANIFEST_NAME).write_text(json.dumps(m), encoding="utf-8")


def test_malformed_entries_are_not_counted_as_problems_not_shown(tmp_path):
    dest = tmp_path / "drive"
    write_folder_backup(dest, _items(tmp_path, 1))
    _damage(dest, malformed=3)
    rep = verify_folder_backup(dest)
    assert rep["ok"] is False
    assert rep["problems"] == []
    assert rep["problems_truncated"] == 0, "nothing was cut from an empty list"
    assert rep["unlisted_failures"] == {"malformed_entries": 3, "bad_signature": 0}


def test_problems_not_shown_counts_the_listed_kinds_cut_by_the_cap(tmp_path, monkeypatch):
    monkeypatch.setattr(fb, "_PROBLEM_CAP", 2)
    dest = tmp_path / "drive"
    write_folder_backup(dest, _items(tmp_path, 5))
    _rot_all(dest, 5)
    _damage(dest, malformed=1)
    rep = verify_folder_backup(dest)
    assert rep["summary"]["checksum_mismatch"] == 5
    assert len(rep["problems"]) == 2
    assert rep["problems_truncated"] == 3
    assert rep["unlisted_failures"]["malformed_entries"] == 1
