"""Row 733: a shaped folder's name with the per-copy temporary ending is a variant too, in both erasers.

In a folder the app does not own, a top-level name that is the app's only through an ending stripped from a shaped folder's
name (``wiki_dumps.tmp``, ``models.oopart``) is left, as any name that is not the app's (row 378). The per-copy ending
``.<8 hex>.oopart`` (``folder_backup._temp_for``) was not stripped, so ``models.1a2b3c4d.oopart`` was not seen as such a
variant. Both matchers now strip it: the in-process erase's ``_shaped_variant`` and the uninstall watcher's ``variant``.
This only ever leaves more: the matchers decide what is NOT taken.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from src.backup.folder_backup import _temp_for
from src.safety import crypto_erase
from src.safety.data_scope import SHAPED_DIRS
from tests.test_erase_shaped_folders_row378 import _run_watcher

_NAMES = ["models.1a2b3c4d.oopart", "wiki_dumps.00000000.oopart", "leases.deadbeef.oopart"]


def _shared(tmp_path: Path, name: str) -> Path:
    shared = tmp_path / "shared"
    shared.mkdir()
    (shared / "holiday.jpg").write_bytes(b"jpeg")
    (shared / name).mkdir()
    (shared / name / "mine.txt").write_bytes(b"own")
    return shared


@pytest.mark.parametrize("name", _NAMES)
def test_the_erase_leaves_a_shaped_name_with_the_per_copy_ending_in_a_shared_folder(tmp_path, monkeypatch, name):
    shared = _shared(tmp_path, name)
    monkeypatch.setenv("OO_DATA_DIR", str(shared))
    assert crypto_erase._shaped_variant(name)
    report = crypto_erase.quick_crypto_erase(confirm=True, data_dir=shared)
    assert report["scope"] == "app-only"
    assert (shared / name / "mine.txt").read_bytes() == b"own" and name in report["left_untouched"]


def test_the_matcher_strips_exactly_the_ending_the_copy_writes():
    for folder in SHAPED_DIRS:
        assert crypto_erase._shaped_variant(_temp_for(Path(folder)).name), folder
    # eight lower-case hex digits and nothing else; a name that is not a shaped folder's is no variant
    for name in ("models.1a2b3c4.oopart", "models.1a2b3c4d5.oopart", "models.1A2B3C4D.oopart", "models.1a2b3c4g.oopart",
                 "models.1a2b3c4d", "models.1a2b3c4d.reassembling", "mine.1a2b3c4d.oopart", "models"):
        assert not crypto_erase._shaped_variant(name), name


@pytest.mark.parametrize("name", _NAMES)
def test_the_watcher_leaves_a_shaped_name_with_the_per_copy_ending_in_a_shared_folder(tmp_path, name):
    shared = _shared(tmp_path, name)
    _run_watcher(tmp_path, shared, broad=True)
    assert (shared / name / "mine.txt").read_bytes() == b"own"


def test_the_watcher_s_matcher_strips_what_the_erase_s_matcher_strips():
    """The watcher is a stand-alone script: its matcher is taken from its parsed source and asked the same names."""
    import ast
    import re

    from src.safety import uninstall
    from src.safety.data_scope import owned_spec

    tree = ast.parse(uninstall._WATCHER_SRC.replace("__PID_PROBE__", "def pid_alive(p): return False"))
    found = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "variant"]
    assert len(found) == 1
    scope = {"re": re, "only": owned_spec(shared=True), "sh": {f: [] for f in SHAPED_DIRS}}
    exec(compile(ast.Module(body=found, type_ignores=[]), "watcher", "exec"), scope)  # noqa: S102 - the project's own source
    for name in (*_NAMES, *(_temp_for(Path(f)).name for f in SHAPED_DIRS), "wiki_dumps.tmp", "models.oopart",
                 "models.1a2b3c4.oopart", "models.1A2B3C4D.oopart", "models.1a2b3c4d", "models.1a2b3c4d.reassembling",
                 "mine.1a2b3c4d.oopart", "models"):
        assert bool(scope["variant"](name)) == crypto_erase._shaped_variant(name), name
