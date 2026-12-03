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


@pytest.fixture(autouse=True)
def _no_pins_left():
    """R812: an erase run here that found its drive lost pins that drive for the rest of the process (src/database/drive_pin.py),
    and every later test of the same process would be told the drive changed. Forgotten after each test, as in
    tests/test_erase_drive_absent_r809.py."""
    yield
    from src.database import drive_pin

    drive_pin._reset_for_tests()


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


def _entry(base: Path, *, whole: bool, names: list[str] | None = None) -> dict:
    """What the erase records as it returns (``_retry_entry``): each entry under the names, by its own identity."""
    entry = ce._retry_entry(base, whole=whole, names=sorted(p.name for p in base.iterdir()) if names is None else names)
    assert entry is not None
    return entry


def test_the_whole_folder_the_erase_was_to_remove_goes_once_its_handles_are_closed(tmp_path, windows_rule, caplog):
    """MUTATION TARGET: no retry (the names stay, and the next start shows a lock screen for a destroyed store)."""
    base = _folder(tmp_path)
    ce._RETRY_NAMES[7] = _entry(base, whole=True)
    with caplog.at_level(logging.WARNING):
        assert ce.retry_names_left(7) > 0
    assert not base.exists()
    assert str(tmp_path) not in caplog.text and "open_omniscience" not in caplog.text, "a count, never a name (R734/R736)"
    assert ce.retry_names_left(7, last=True) == 0 and 7 not in ce._RETRY_NAMES


def test_a_kept_folder_loses_only_the_app_s_names_the_erase_could_not_remove(tmp_path, windows_rule):
    base = _folder(tmp_path)
    (base / "notes.txt").write_text("the operator's", encoding="utf-8")
    ce._RETRY_NAMES[8] = _entry(base, whole=False, names=["open_omniscience.db", "corpus", "../escape", ""])
    assert ce.retry_names_left(8, last=True) == 2
    assert sorted(p.name for p in base.iterdir()) == ["notes.txt", "open_omniscience.db-wal"], "only the names it recorded"


def test_nothing_is_removed_through_a_folder_that_became_a_link(tmp_path, windows_rule):
    real = _folder(tmp_path)
    link = tmp_path / "link"
    try:
        link.symlink_to(real, target_is_directory=True)
    except OSError:
        pytest.skip("this platform does not let the test make a folder link")
    ce._RETRY_NAMES[9] = {**_entry(real, whole=True), "base": str(link)}
    assert ce.retry_names_left(9, last=True) == 0 and (real / "open_omniscience.db").exists()


def test_off_windows_nothing_is_recorded_or_retried(tmp_path, monkeypatch):
    monkeypatch.setattr(ce, "_open_names_stay", lambda: False)
    base = _folder(tmp_path)
    ce._RETRY_NAMES[10] = _entry(base, whole=True)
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
    try:
        ce._RETRY_NAMES[11] = _entry(base, whole=True)   # recorded while held, as the erase records it
        assert ce._RETRY_NAMES[11]["tree"], "an open file's identity can be read"
        ce.retry_names_left(11)
        assert (base / "open_omniscience.db").exists(), "held open: Windows keeps the name"
        assert 11 not in ce._RETRY_NAMES, "one retry only: a name still held then stays"
        ce._RETRY_NAMES[11] = _entry(base, whole=True)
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
    assert {parts[0] for parts, _is_dir, _fid in entry["tree"]} == set(entry["names"]), "each with its own identity"


def test_another_folder_at_the_same_path_is_left_alone(tmp_path, windows_rule):
    """Security read: a sync client (or another drive under the same letter) puts a folder back at that path before the retry; it is
    not the folder the erase was on, so nothing of it is removed. MUTATION TARGET: the identity check."""
    base = _folder(tmp_path)
    ident = ce._dir_ident(base)
    entry = _entry(base, whole=True)
    aside = tmp_path / "aside"
    base.rename(aside)          # the erased folder is kept alive elsewhere, so its file id cannot be reused by the new one
    back = _folder(tmp_path)
    assert ce._dir_ident(back) != ident
    ce._RETRY_NAMES[12] = entry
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
    ce._RETRY_NAMES[13] = _entry(base, whole=True)
    (base / "synced-back.txt").write_text("the operator's", encoding="utf-8")
    assert ce.retry_names_left(13, last=True) == 3
    assert [p.name for p in base.iterdir()] == ["synced-back.txt"]


def test_another_file_put_at_a_recorded_name_is_left(tmp_path, windows_rule):
    """After the merge onto row 602: a name goes only while it is still the entry the erase recorded there. A file a sync client or
    the operator put at a store's name before the retry is not the erase's: it stays, and so does the folder that holds it.
    MUTATION TARGET: the identity check on each name (names alone removed it)."""
    base = _folder(tmp_path)
    ce._RETRY_NAMES[14] = _entry(base, whole=True)
    (base / "open_omniscience.db").rename(tmp_path / "aside.db")   # kept alive elsewhere, so its file id is not reused
    (base / "open_omniscience.db").write_text("put back", encoding="utf-8")
    assert ce.retry_names_left(14, last=True) == 2
    assert [p.name for p in base.iterdir()] == ["open_omniscience.db"]
    assert (base / "open_omniscience.db").read_text(encoding="utf-8") == "put back"


def test_what_arrived_inside_a_recorded_folder_is_left_with_that_folder(tmp_path, windows_rule):
    """A recorded folder is never removed as a tree: its recorded entries go one by one, and the folder only once empty.
    MUTATION TARGET: a tree removal of a recorded folder."""
    base = _folder(tmp_path)
    ce._RETRY_NAMES[15] = _entry(base, whole=False, names=["corpus"])
    (base / "corpus" / "arrived.txt").write_text("the operator's", encoding="utf-8")
    assert ce.retry_names_left(15, last=True) == 0, "the folder is still there: nothing is said to be gone"
    assert [p.name for p in (base / "corpus").iterdir()] == ["arrived.txt"]
    assert (base / "open_omniscience.db").exists(), "a name that was not recorded"


def test_a_recorded_folder_that_became_a_link_is_never_entered(tmp_path, windows_rule):
    """MUTATION TARGET: the folder identity check on the way down (the link's target would lose a file of the recorded name)."""
    base = _folder(tmp_path)
    entry = _entry(base, whole=False, names=["corpus"])
    elsewhere = tmp_path / "elsewhere"
    (base / "corpus").rename(elsewhere)
    try:
        (base / "corpus").symlink_to(elsewhere, target_is_directory=True)
    except OSError:
        pytest.skip("this platform does not let the test make a folder link")
    ce._RETRY_NAMES[16] = entry
    assert ce.retry_names_left(16, last=True) == 0
    assert (elsewhere / "seg-1.db").exists() and (base / "corpus").is_symlink()


def test_a_recorded_link_is_removed_and_never_followed(tmp_path, windows_rule):
    base = _folder(tmp_path)
    outside = tmp_path / "outside.txt"
    outside.write_text("not in the data folder", encoding="utf-8")
    try:
        (base / "pointer").symlink_to(outside)
    except OSError:
        pytest.skip("this platform does not let the test make a link")
    ce._RETRY_NAMES[17] = _entry(base, whole=True)
    assert ce.retry_names_left(17, last=True) == 4 and not base.exists()
    assert outside.read_text(encoding="utf-8") == "not in the data folder"


def test_too_much_left_behind_records_nothing(tmp_path, windows_rule, monkeypatch):
    base = _folder(tmp_path)
    monkeypatch.setattr(ce, "_RETRY_MAX", 2)
    assert ce._retry_entry(base, whole=True, names=sorted(p.name for p in base.iterdir())) is None


class _Born:
    """A stat result with a creation time of the test's choosing (a file system that gives one)."""

    def __init__(self, st: os.stat_result, born: int | None) -> None:
        self._st, self.st_birthtime_ns = st, born

    def __getattr__(self, name):
        return getattr(self._st, name)


def _stand_in_lstat(monkeypatch, born: dict):
    from tests.os_scope import scope_os

    real = os.lstat
    scope_os(monkeypatch, ce, lstat=lambda p, **k: _Born(real(p, **k), born.get(Path(p).name, 5)))


@pytest.mark.parametrize("later", [222, None])
def test_the_same_file_id_with_another_creation_time_is_left(tmp_path, windows_rule, monkeypatch, later):
    """Security reads: where file ids come from the directory slot (FAT, exFAT), a file made in a freed slot before the retry has
    the recorded device and id. Its creation time is not the recorded one (or cannot be read): the name stays.
    MUTATION TARGET: the creation time left out of the identity."""
    base = _folder(tmp_path)
    born: dict = {"open_omniscience.db": 111}
    _stand_in_lstat(monkeypatch, born)
    ce._RETRY_NAMES[18] = _entry(base, whole=False, names=["open_omniscience.db", "open_omniscience.db-wal"])
    born["open_omniscience.db"] = later
    assert ce.retry_names_left(18, last=True) == 1, "the other recorded name, unchanged, goes"
    assert sorted(p.name for p in base.iterdir()) == ["corpus", "open_omniscience.db"]


def test_one_retry_only_then_the_entry_is_forgotten(tmp_path, windows_rule):
    """Security reads: a retry forgets its entry whatever it removed, so a later call never acts on an old record, even when the
    very same file is at the recorded name again. MUTATION TARGET: the entry kept after a retry without ``last``."""
    base = _folder(tmp_path)
    ce._RETRY_NAMES[19] = _entry(base, whole=False, names=["open_omniscience.db"])
    aside = tmp_path / "aside.db"
    os.link(base / "open_omniscience.db", aside)             # the same file, kept under another name
    assert ce.retry_names_left(19) == 1 and 19 not in ce._RETRY_NAMES
    os.link(aside, base / "open_omniscience.db")             # the recorded entry itself is at its name again
    assert ce.retry_names_left(19) == 0 and (base / "open_omniscience.db").exists()
