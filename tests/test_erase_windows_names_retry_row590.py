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
    ce._RETRY_NAMES[7] = {"base": str(base), "ident": ce._dir_ident(base), "whole": True,
                          "names": sorted(p.name for p in base.iterdir())}
    with caplog.at_level(logging.WARNING):
        assert ce.retry_names_left(7) > 0
    assert not base.exists()
    assert str(tmp_path) not in caplog.text and "open_omniscience" not in caplog.text, "a count, never a name (R734/R736)"
    assert ce.retry_names_left(7, last=True) == 0 and 7 not in ce._RETRY_NAMES


def test_a_kept_folder_loses_only_the_app_s_names_the_erase_could_not_remove(tmp_path, windows_rule):
    base = _folder(tmp_path)
    (base / "notes.txt").write_text("the operator's", encoding="utf-8")
    ce._RETRY_NAMES[8] = {"base": str(base), "ident": ce._dir_ident(base), "whole": False, "names": ["open_omniscience.db", "corpus", "../escape", ""]}
    assert ce.retry_names_left(8, last=True) == 2
    assert sorted(p.name for p in base.iterdir()) == ["notes.txt", "open_omniscience.db-wal"], "only the names it recorded"


def test_nothing_is_removed_through_a_folder_that_became_a_link(tmp_path, windows_rule):
    real = _folder(tmp_path)
    link = tmp_path / "link"
    try:
        link.symlink_to(real, target_is_directory=True)
    except OSError:
        pytest.skip("this platform does not let the test make a folder link")
    ce._RETRY_NAMES[9] = {"base": str(link), "ident": ce._dir_ident(real), "whole": True, "names": []}
    assert ce.retry_names_left(9, last=True) == 0 and (real / "open_omniscience.db").exists()


def test_off_windows_nothing_is_recorded_or_retried(tmp_path, monkeypatch):
    monkeypatch.setattr(ce, "_open_names_stay", lambda: False)
    base = _folder(tmp_path)
    ce._RETRY_NAMES[10] = {"base": str(base), "ident": ce._dir_ident(base), "whole": True, "names": []}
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
    ce._RETRY_NAMES[11] = {"base": str(base), "ident": ce._dir_ident(base), "whole": True,
                           "names": sorted(p.name for p in base.iterdir())}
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
    monkeypatch.setattr(ce, "_remove_base", lambda base, fd: False)     # a name its own handle kept: the folder is still there
    monkeypatch.setattr(ce, "retry_names_left", lambda g, last=False: seen.append((dict(ce._RETRY_NAMES.get(g) or {}), last)))
    ce.quick_crypto_erase(confirm=True, data_dir=data)
    assert seen and seen[-1][1] is True
    entry = seen[-1][0]
    assert entry["base"] == str(data) and entry["whole"] is True and entry["ident"] == ce._dir_ident(data)
    assert entry["names"] == sorted(p.name for p in data.iterdir()), "the names there when the erase returned"


def test_another_folder_at_the_same_path_is_left_alone(tmp_path, windows_rule):
    """Security read: a sync client (or another drive under the same letter) puts a folder back at that path before the retry; it is
    not the folder the erase was on, so nothing of it is removed. MUTATION TARGET: the identity check."""
    base = _folder(tmp_path)
    ident = ce._dir_ident(base)
    aside = tmp_path / "aside"
    base.rename(aside)          # the erased folder is kept alive elsewhere, so its file id cannot be reused by the new one
    back = _folder(tmp_path)
    assert ce._dir_ident(back) != ident
    ce._RETRY_NAMES[12] = {"base": str(base), "ident": ident, "whole": True, "names": []}
    assert ce.retry_names_left(12, last=True) == 0 and (back / "open_omniscience.db").exists()


def _shaped_erase(tmp_path, monkeypatch):
    from tests.test_erase_shaped_folders_row378 import _app_entries

    monkeypatch.setattr(ce, "_walk_fd", lambda hold: None)               # Windows walks by path
    monkeypatch.setattr(ce, "_remove_shaped", lambda *a, **k: None)      # the app's blob in models/ held open: not removed
    seen: list = []
    real = ce.retry_names_left

    def spy(g, last=False):
        seen.append(dict(ce._RETRY_NAMES.get(g) or {}))
        return real(g, last=last)

    monkeypatch.setattr(ce, "retry_names_left", spy)
    data = tmp_path / "OOS data"
    data.mkdir()
    _app_entries(data)
    (data / "models" / "my-model.gguf").write_bytes(b"own weights")
    report = ce.quick_crypto_erase(confirm=True, data_dir=data)
    return data, report, seen


def test_a_shaped_folder_kept_for_the_operator_s_files_is_never_retried_whole(tmp_path, windows_rule, monkeypatch):
    """Security reads (both, HIGH): models/ held one app file the erase could not unlink and the operator's own model; the erase
    keeps it (row 378: entry by entry, never whole) and so does the retry. MUTATION TARGET: shaped folders left out of the names."""
    data, report, seen = _shaped_erase(tmp_path, monkeypatch)
    assert report.get("shaped_left", {}).get("models"), report.get("shaped_left")
    assert seen and all("models" not in e.get("names", []) and not e.get("whole") for e in seen), seen
    assert (data / "models" / "my-model.gguf").read_bytes() == b"own weights"


def test_a_folder_the_erase_could_not_reach_records_nothing(tmp_path, windows_rule, monkeypatch):
    """R809/R812: the drive lost during the erase: nothing is recorded, so nothing is retried on whatever is there later."""
    data = _folder(tmp_path)
    monkeypatch.setattr(ce, "_drive_lost", lambda anchor: True)
    monkeypatch.setattr(ce, "_remove_base", lambda base, fd: False)     # the folder still there: it would have been recorded
    seen: list = []
    monkeypatch.setattr(ce, "retry_names_left", lambda g, last=False: seen.append(dict(ce._RETRY_NAMES.get(g) or {})))
    ce.quick_crypto_erase(confirm=True, data_dir=data)
    assert seen and all(e == {} for e in seen), seen


def test_the_panic_wipe_retries_only_after_its_report_is_measured():
    """Security read: the report says what the erase did when it returned; on the path that returns it, the retry comes after
    settle_removed, never before (the only earlier one is on the failure path, where no report is returned)."""
    import inspect

    src = inspect.getsource(panic.panic_wipe)
    settle = src.index("settle_removed(report)  # R802 (5)")
    assert "retry_names_left(generation, last=True)" in src[settle:src.index("return report", settle)]
    wipe = src[src.rindex("finish_holder_check(report, generation)", 0, settle):settle]
    before = wipe.split("except BaseException:", 1)
    assert len(before) == 2 and "retry_names_left(" not in before[0], "no retry on the way to the report"
    assert "raise" in before[1].split("finally:", 1)[0] and "_arm_late_rescrub(generation, retry_now=False)" in wipe


def test_a_whole_folder_retry_leaves_what_arrived_after_the_erase(tmp_path, windows_rule):
    """Security read (low): a sync client or the operator adds an entry to the same folder before the retry; the folder is no longer
    removed whole, only the names that were there when the erase returned. MUTATION TARGET: the subset check."""
    base = _folder(tmp_path)
    ce._RETRY_NAMES[13] = {"base": str(base), "ident": ce._dir_ident(base), "whole": True,
                           "names": sorted(p.name for p in base.iterdir())}
    (base / "synced-back.txt").write_text("the operator's", encoding="utf-8")
    assert ce.retry_names_left(13, last=True) == 3
    assert [p.name for p in base.iterdir()] == ["synced-back.txt"]
