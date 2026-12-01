"""Row 590 (lane I's Windows triage, P6): on Windows a name the app's own pool or the erase's kept descriptors held open could not be
unlinked (no open file is removed there, and nothing retried), so a destroyed store kept its name and the next start showed a lock
screen for it. The erase now records what it meant to remove, and once the pool is disposed (the panic wipe) and again once the kept
descriptors are let go (the late pass, or the quick erase's own close) the same removal is made again: the whole data folder when the
erase was to remove it, else only the app's names it could not remove. The report keeps what was measured when the erase returned;
the retry logs a count, never a name. The Windows rule is stood in on every platform through ``_open_names_stay``.
"""
from __future__ import annotations

import logging
import os
from pathlib import Path

import pytest

from src.safety import crypto_erase as ce
from src.safety import panic


@pytest.fixture()
def windows_rule(monkeypatch):
    monkeypatch.setattr(ce, "_open_names_stay", lambda: True)
    yield
    ce._RETRY_NAMES.clear()


def _folder(tmp_path: Path) -> Path:
    base = tmp_path / "OOS data"
    (base / "corpus").mkdir(parents=True)
    (base / "open_omniscience.db").write_bytes(os.urandom(4096))
    (base / "open_omniscience.db-wal").write_bytes(b"\0" * 64)
    (base / "corpus" / "seg-1.db").write_bytes(os.urandom(4096))
    return base


def test_the_whole_folder_the_erase_was_to_remove_goes_once_its_handles_are_closed(tmp_path, windows_rule, caplog):
    """MUTATION TARGET: no retry (the names stay, and the next start shows a lock screen for a destroyed store)."""
    base = _folder(tmp_path)
    ce._RETRY_NAMES[7] = {"base": str(base), "whole": True, "names": []}
    with caplog.at_level(logging.WARNING):
        assert ce.retry_names_left(7) > 0
    assert not base.exists()
    assert str(tmp_path) not in caplog.text and "open_omniscience" not in caplog.text, "a count, never a name (R734/R736)"
    assert ce.retry_names_left(7, last=True) == 0 and 7 not in ce._RETRY_NAMES


def test_a_kept_folder_loses_only_the_app_s_names_the_erase_could_not_remove(tmp_path, windows_rule):
    base = _folder(tmp_path)
    (base / "notes.txt").write_text("the operator's", encoding="utf-8")
    ce._RETRY_NAMES[8] = {"base": str(base), "whole": False, "names": ["open_omniscience.db", "corpus", "../escape", ""]}
    assert ce.retry_names_left(8, last=True) == 2
    assert sorted(p.name for p in base.iterdir()) == ["notes.txt", "open_omniscience.db-wal"], "only the names it recorded"


def test_nothing_is_removed_through_a_folder_that_became_a_link(tmp_path, windows_rule):
    real = _folder(tmp_path)
    link = tmp_path / "link"
    try:
        link.symlink_to(real, target_is_directory=True)
    except OSError:
        pytest.skip("this platform does not let the test make a folder link")
    ce._RETRY_NAMES[9] = {"base": str(link), "whole": True, "names": []}
    assert ce.retry_names_left(9, last=True) == 0 and (real / "open_omniscience.db").exists()


def test_off_windows_nothing_is_recorded_or_retried(tmp_path, monkeypatch):
    monkeypatch.setattr(ce, "_open_names_stay", lambda: False)
    base = _folder(tmp_path)
    ce._RETRY_NAMES[10] = {"base": str(base), "whole": True, "names": []}
    try:
        assert ce.retry_names_left(10, last=True) == 0 and base.exists()
    finally:
        ce._RETRY_NAMES.clear()


def test_the_late_pass_lets_the_descriptors_go_and_then_retries(monkeypatch):
    calls: list = []
    monkeypatch.setattr(ce, "rescrub_held", lambda **k: calls.append(("rescrub", k["close"], k["generation"])))
    monkeypatch.setattr(ce, "retry_names_left", lambda g, last=False: calls.append(("retry", g, last)))
    panic._late_pass(3)
    assert calls == [("rescrub", True, 3), ("retry", 3, True)], "the names after the descriptors that held them"


@pytest.mark.skipif(os.name != "nt", reason="Windows refuses to unlink an open file; elsewhere the name goes at once")
def test_on_windows_a_name_held_open_stays_and_goes_once_it_is_closed(tmp_path):
    base = _folder(tmp_path)
    held = os.open(base / "open_omniscience.db", os.O_RDONLY)
    ce._RETRY_NAMES[11] = {"base": str(base), "whole": True, "names": []}
    try:
        ce.retry_names_left(11)
        assert (base / "open_omniscience.db").exists(), "held open: Windows keeps the name"
    finally:
        os.close(held)
    assert ce.retry_names_left(11, last=True) > 0 and not base.exists()


def test_the_erase_records_what_it_meant_to_remove_and_retries_it_after_its_own_close(tmp_path, windows_rule, monkeypatch):
    """The quick erase: the entry is made by the erase itself and retried (and forgotten) once its descriptors are closed."""
    from tests.test_erase_copies_r823 import _plaintext

    data = tmp_path / "OOS data"
    data.mkdir()
    _plaintext(data / "open_omniscience.db")
    seen: list = []
    monkeypatch.setattr(ce, "retry_names_left", lambda g, last=False: seen.append((dict(ce._RETRY_NAMES.get(g) or {}), last)))
    ce.quick_crypto_erase(confirm=True, data_dir=data)
    assert seen and seen[-1][1] is True
    entry = seen[-1][0]
    assert entry["base"] == str(data) and entry["whole"] is True
