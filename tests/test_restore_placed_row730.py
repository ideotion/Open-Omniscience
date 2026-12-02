"""Row 730: the restore summary says two results it used to pass over.

A file another program changed after it was placed and a file placed but not read again each have their own
sentence, in every language. The page code is run as shipped, with the real locale files.
Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from src.backup import import_queue

ROOT = Path(__file__).resolve().parents[1]


def test_the_page_says_each_field_as_real_code():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    r = subprocess.run([node, str(ROOT / "tests" / "restore_placed_row730_node_test.js")], capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert r.returncode == 0, r.stdout + r.stderr


def test_the_fields_the_page_reads_are_the_ones_the_restore_and_the_queue_send():
    """The page reads these names; the restore returns them and the queue summary carries them."""
    restore = (ROOT / "src" / "backup" / "folder_backup.py").read_text(encoding="utf-8")
    queue = Path(import_queue.__file__).read_text(encoding="utf-8")
    page = (ROOT / "src" / "static" / "app-backup.js").read_text(encoding="utf-8")
    for field in ("changed_after_placing", "changed_after_placing_list", "placed_not_read_back", "placed_not_read_back_list"):
        assert f'"{field}": ' in restore, field
        assert f'"{field}": ' in queue, field
        assert f"p.{field}" in page, field
