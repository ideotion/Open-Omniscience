"""Row 580 (R888 (4)): what a crash leaves in ``<data>/corpus/recovery`` at each point of a recovery copy's life, and what the
three sweeps do with it. These tests pin behaviour that is already there; they change no code.

A recovery copy is written under its final name (``seg-<n>.check.db``, created exclusively), then its journal
(``seg-<n>.check.db-journal``); SQLite rolls the COPY back; the copy is checked and removed. It has no temporary name and is
never moved over the real file (the real file is rolled back in place, after the copy is gone). So a crash leaves one of the
states in :data:`STATES`, each under names every sweep knows.

* the unlock sweep (``segment_open.sweep_recovery_leftovers``) overwrites page 1 of each file (R854 (4)), then removes its name;
* the erase (``crypto_erase``) rewrites each file whole, counts it as a recovery copy and never names it;
* the uninstall's watcher rewrites each file whole and removes the folder with the data folder, as it does ``corpus/``.
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path

import pytest

from src.database import segment_open, segment_write
from src.safety import crypto_erase, uninstall
from tests import test_segment_recovery as _r
from tests.os_scope import scope_os
from tests.test_erase_hard_links_r839 import _run_watcher

data, shared, _no_writer_left = _r.data, _r.shared, _r._no_writer_left
PAGE = segment_open.SEGMENT_PAGE_SIZE
posix_only = pytest.mark.skipif(os.name != "posix", reason="the erase's counting sweep and the kept descriptors are POSIX")

_MARK = b"zq-article-text "
_COPY, _JOURNAL, _WAL, _SHM = "seg-1.check.db", "seg-1.check.db-journal", "seg-1.check.db-wal", "seg-1.check.db-shm"


def _body(kind: str, size: int) -> bytes:
    """A copy's bytes: a plaintext segment's (SQLite's own header, then readable text) or an encrypted one's (no header)."""
    if kind == "plain":
        return (b"SQLite format 3\x00" + _MARK * (size // len(_MARK) + 1))[:size]
    return os.urandom(size)


#: Each crash point, as the files it leaves in the folder: name -> size in bytes (None: the copy's page 1 already overwritten
#: by an interrupted removal). The folder alone is the first and the last state.
STATES: dict[str, dict[str, int | None]] = {
    "the folder made, nothing in it yet": {},
    "the copy created, nothing written": {_COPY: 0},
    "the copy half written": {_COPY: PAGE + PAGE // 2},
    "the copy written, no journal yet": {_COPY: 3 * PAGE + 100},
    "the journal half written": {_COPY: 3 * PAGE + 100, _JOURNAL: 700},
    "the copy and its journal written, not yet opened": {_COPY: 3 * PAGE + 100, _JOURNAL: 2 * PAGE + 520},
    "a refused copy's log and log index beside it": {_COPY: 3 * PAGE + 100, _WAL: PAGE + 56, _SHM: 8 * PAGE},
    "the copy and all three side files": {_COPY: 3 * PAGE + 100, _JOURNAL: 2 * PAGE + 520, _WAL: PAGE + 56, _SHM: 8 * PAGE},
    "the removal begun: page 1 gone, the name still there": {_COPY: None, _JOURNAL: 2 * PAGE + 520},
    "the copy removed, its journal left": {_JOURNAL: 2 * PAGE + 520},
}
_CASES = [pytest.param(state, kind, id=f"{state} [{kind}]") for state in STATES for kind in ("plain", "encrypted")]


def _plant(base: Path, state: str, kind: str) -> dict[str, bytes]:
    """The files of one crash point in ``<base>/corpus/recovery`` (0700, as the recovery makes it); name -> bytes."""
    folder = base / "corpus" / "recovery"
    folder.parent.mkdir(mode=0o700, exist_ok=True)
    folder.mkdir(mode=0o700)
    made: dict[str, bytes] = {}
    for name, size in STATES[state].items():
        body = _body(kind, 3 * PAGE + 100 if size is None else size)
        if size is None:
            body = os.urandom(PAGE) + body[PAGE:]
        (folder / name).write_bytes(body)
        if os.name == "posix":
            os.chmod(folder / name, 0o600)
        made[name] = body
    return made


class _Held:
    """Read descriptors on the planted files, which still read them after their names are gone."""

    def __init__(self, folder: Path, made: dict[str, bytes]) -> None:
        self.made = made
        self.fds = {name: _r._keep_open(folder / name) for name in made}

    def after(self) -> dict[str, bytes]:
        return {name: _r._read_at(fd, len(self.made[name]) + PAGE, 0) for name, fd in self.fds.items()}

    def close(self) -> None:
        for fd in self.fds.values():
            os.close(fd)


def _rewritten_whole(name: str, before: bytes, after: bytes) -> None:
    assert len(after) >= len(before), name
    if name.endswith("-shm"):
        assert after == bytes(len(after)), "a log index is written in zeros"
        return
    assert _MARK not in after, f"{name}: no readable text is left"
    for off in range(0, len(before), PAGE):
        assert after[off:off + PAGE] != before[off:off + PAGE], f"{name}: the page at {off} was not rewritten"


# --- the names --------------------------------------------------------------------------------------------------------------


def _watcher_pattern() -> re.Pattern[str]:
    found = re.search(r'^CHK = re\.compile\(r"([^"]+)"\)', uninstall._WATCHER_SRC, re.MULTILINE)
    assert found is not None, "the watcher's pattern for a recovery copy's names"
    return re.compile(found.group(1))


def test_the_three_sweeps_know_exactly_the_same_names():
    """The unlock sweep (two patterns), the erase and the uninstall's watcher (which cannot import the others) agree on every
    name: a copy, its journal, its log and its log index, for segments 1 to 9999, and nothing else."""
    watcher = _watcher_pattern()
    names = [f"seg-{n}.check.db{s}" for n in (0, 1, 7, 64, 9999, 10000)
             for s in ("", "-journal", "-wal", "-shm", "-wall", "-journal-x", ".tmp", "\n", "-journal\n", "-WAL")]
    names += ["seg-01.check.db", "seg-1.check.db.tmp", ".seg-1.check.db", "seg-1.db", "seg-1.check", "recovery", "seg-1.CHECK.db"]
    for name in names:
        unlock = bool(segment_open._COPY_RE.match(name) or segment_open._COPY_LOG_RE.match(name))
        assert bool(crypto_erase._RECOVERY_RE.match(name)) == unlock, repr(name)
        assert (watcher.fullmatch(name) is not None) == unlock, repr(name)
    for names_of_a_state in STATES.values():
        for name in names_of_a_state:
            assert crypto_erase._RECOVERY_RE.match(name) and watcher.fullmatch(name), name
    assert segment_open.RECOVERY_DIR == crypto_erase.RECOVERY_DIR == "recovery"
    assert '["corpus", "recovery"]' in uninstall._WATCHER_SRC, "the watcher looks for a copy in corpus/recovery, nowhere else"


def test_a_real_recovery_never_puts_another_name_in_the_folder(data, shared, tmp_path, monkeypatch):
    """A copy has no temporary name and nothing is renamed: every name a recovery creates in its folder, and every name
    that is there when the copy is removed, is one the three sweeps know."""
    segment_write.open_writer(shared).close()
    p = _r._hot_journal(data, tmp_path)
    _r._tear(p, 100)
    created: list[str] = []
    listed: list[str] = []
    real_through, real_remove = segment_open._copy_through, segment_open._remove_copies_of

    def through(src_fd, d, name, size):
        created.append(name)
        return real_through(src_fd, d, name, size)

    def remove(d, seg_no):
        listed.extend(d.listdir())
        return real_remove(d, seg_no)

    monkeypatch.setattr(segment_open, "_copy_through", through)
    monkeypatch.setattr(segment_open, "_remove_copies_of", remove)
    renamed: list[tuple] = []
    # Replaced only as segment_open sees them (R351): never for the whole process.
    scope_os(
        monkeypatch,
        segment_open,
        **{c: (lambda *a, _c=c, **k: renamed.append((_c, a)) or pytest.fail(_c)) for c in ("rename", "replace", "link")},
    )
    got = segment_open.open_segment(_r._row(shared, 1))
    got.close()
    assert created == [_COPY, _JOURNAL] and not renamed
    watcher = _watcher_pattern()
    assert listed and all(crypto_erase._RECOVERY_RE.match(n) and watcher.fullmatch(n) for n in listed), listed
    assert not (data / "corpus" / "recovery").exists()


# --- the unlock sweep -------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(("state", "kind"), _CASES)
def test_the_unlock_sweep_overwrites_page_one_then_removes_each_file(data, state, kind, monkeypatch):
    """R854 (4)/(5): page 1 of each file (a journal's header) is overwritten before its name goes, the emptied folder goes
    too, and the segment beside it is not touched. With segment writing switched off as well: the sweep makes nothing."""
    monkeypatch.setattr(segment_open, "SEGMENT_WRITES_ENABLED", False)
    made = _plant(data, state, kind)
    seg = data / "corpus" / "seg-1.db"
    seg.write_bytes(_body(kind, 2 * PAGE))
    (data / "corpus" / "seg-1.db-journal").write_bytes(_body(kind, PAGE + 520))
    beside = _r._files(seg.parent)
    folder = segment_open.recovery_folder()
    held = _Held(folder, made)
    try:
        assert segment_open.sweep_recovery_leftovers() == len(made)
        after = held.after()
    finally:
        held.close()
    for name, before in made.items():
        n = min(len(before), PAGE)
        assert len(after[name]) == len(before), name
        assert n == 0 or after[name][:n] != before[:n], f"{name}: page 1 overwritten before the name went"
        assert after[name][n:] == before[n:], f"{name}: the unlock sweep writes page 1 only (R854 (4))"
    assert not folder.exists(), "nothing of the app's is left, and the empty folder goes"
    assert _r._files(seg.parent) == beside, "the segment and its journal are never touched by the sweep"


def test_the_unlock_sweep_runs_at_every_unlock_before_any_segment_is_read(data, shared, monkeypatch):
    """The sweep is the first thing the background open does, with no segment registered and segment writing switched off."""
    monkeypatch.setattr(segment_open, "SEGMENT_WRITES_ENABLED", False)
    made = _plant(data, "the copy and all three side files", "plain")
    folder = segment_open.recovery_folder()
    (folder / "notes.txt").write_bytes(b"not the app's")
    (folder / "seg-1.check.db.tmp").write_bytes(b"not a name the app makes")
    try:
        assert segment_open.start_background_open(lambda: shared) is None, "no segment is registered: nothing is opened"
    finally:
        segment_open.close_all()
    assert sorted(x.name for x in folder.iterdir()) == ["notes.txt", "seg-1.check.db.tmp"], "only the app's names go"
    assert made


# --- the erase --------------------------------------------------------------------------------------------------------------


@posix_only
@pytest.mark.parametrize(("state", "kind"), _CASES)
def test_the_erase_rewrites_each_file_whole_counts_it_and_never_names_it(tmp_path, state, kind):
    """R854 / R888 (4): at every crash point the erase rewrites each file in the folder whole (a plaintext copy has no key to
    destroy, and no record names a copy, so none is ever "destroyed" on page 1 alone), removes it and the folder, and its
    report counts the files as recovery copies without a name."""
    base = tmp_path / "OOS data"
    base.mkdir()
    made = _plant(base, state, kind)
    held = _Held(base / "corpus" / "recovery", made)
    try:
        report = crypto_erase.quick_crypto_erase(confirm=True, data_dir=base)
        after = held.after()
    finally:
        held.close()
    seg = report["corpus_segments"]
    assert seg["recovery_copies"] == len(made), seg
    assert seg["overwritten"] == len(made) and seg["destroyed"] == 0, seg
    assert seg["partially_overwritten"] == seg["not_overwritten"] == seg["left"] == seg["foreign"] == 0, seg
    assert seg["corpus"] == ("overwritten" if made else None), seg
    for name, before in made.items():
        _rewritten_whole(name, before, after[name])
    assert not base.exists(), "the copies, their folder, the corpus folder and the data folder are gone"
    assert "check.db" not in json.dumps(report, default=str), "counted, never named"


# --- the uninstall ----------------------------------------------------------------------------------------------------------


@posix_only
@pytest.mark.parametrize(("state", "kind"), _CASES)
def test_the_uninstall_rewrites_each_file_whole_and_removes_the_folder(tmp_path, state, kind):
    """At every crash point the uninstall's watcher rewrites each file in ``corpus/recovery`` whole before it removes it, the
    same as a segment file beside it in ``corpus/``, and the folder goes with the data folder; its log says nothing was left."""
    base = tmp_path / "OOS data"
    base.mkdir()
    made = _plant(base, state, kind)
    seg = base / "corpus" / "seg-1.db"
    seg_before = _body(kind, 3 * PAGE + 100)
    seg.write_bytes(seg_before)
    held = _Held(base / "corpus" / "recovery", made)
    seg_fd = _r._keep_open(seg)
    try:
        log = _run_watcher(tmp_path, base)
        after = held.after()
        seg_after = _r._read_at(seg_fd, len(seg_before) + PAGE, 0)
    finally:
        held.close()
        os.close(seg_fd)
    for name, before in made.items():
        _rewritten_whole(name, before, after[name])
    _rewritten_whole("seg-1.db", seg_before, seg_after)
    assert not base.exists(), "the copies, their folder, the corpus folder and the data folder are gone"
    assert "INCOMPLETE" not in log and "NOT COMPLETE" not in log and "not overwritten" not in log, log
    assert "check.db" not in log and "partially overwritten" not in log, log
