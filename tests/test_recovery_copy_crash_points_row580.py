"""Row 580 (R888 (4)): a torn segment's recovery copy (R854, lane S's row 409 stage 4d; row 470 makes it on Windows too) left by a
crash at any point of its life, and its folder ``<data>/corpus/recovery``, are covered by the unlock sweep, the panic wipe and the
uninstall the way ``corpus/`` itself is: overwritten, then removed, the folder with them.

The crash points follow ``segment_open._confirm_on_a_copy``: the folder made and still empty; the copy partly written; the copy
written and its journal not yet; the journal partly written; both written (before the check); the copy rolled back by the check
(SQLite has deleted the copy's journal); the removal under way (the copy's page 1 overwritten, not yet unlinked; the copy gone and
its journal left; the journal's header overwritten, not yet unlinked); and a copy whose journal said WAL, with the ``-wal`` and
``-shm`` that SQLite made before the refusal. The real segment and its hot journal are beside it each time, as a recovery needs.

- The panic wipe rewrites every copy file whole (no name, no folder and no header is evidence of encryption: R820/R823), says it
  "overwritten", never "destroyed" (R815), counts it and never names it (R806); the folder goes with the data folder.
- The uninstall's watcher rewrites every copy file whole and removes the folder; its log names none of them.
- The unlock sweep overwrites each copy file's page 1 (a journal's header) with random bytes, syncs, unlinks it (R854 (4)), never
  touches the real segment or its journal, and removes the folder once it is empty.

This is the web lane's file, brought over beside ``tests/test_recovery_copy_sweeps_row580.py`` (written without sight of it),
cut down to what that file does not hold: the erase with a REAL segment, its hot journal and (on an encrypted install) its record
entry beside the copies, so that the counts show a copy is never "destroyed" where its segment is; the same erase asked the way
the panic wipe asks it (descriptors kept, the holder check left to the caller); the erase's walk by path (Windows); and, for the
unlock sweep and the uninstall, the one crash point the other file's ten states lack (the journal alone, its header already
overwritten by an interrupted removal). The unlock sweep and the uninstall at the other points are in the other file.
"""
from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

import pytest

from src.database import segment_open
from src.database.connect import have_driver
from src.safety import crypto_erase
from tests.os_scope import scope_os
from tests.test_erase_copies_r823 import _encrypted, _erase, _Kept, _plaintext, _segment_entry
from tests.test_erase_hard_links_r839 import _run_watcher

sqlcipher_only = pytest.mark.skipif(not have_driver(), reason="sqlcipher3 not installed")
posix_only = pytest.mark.skipif(os.name != "posix", reason="the segment sweep keeps descriptors through a folder handle (POSIX)")

PAGE = segment_open.SEGMENT_PAGE_SIZE
_COPY = "seg-1.check.db"
_JOURNAL = _COPY + "-journal"
_MARKS = (b"plaintext-row", b"SQLite format 3")

_POINTS = ["folder", "copy-partial", "copy", "journal-partial", "both", "rolled-back", "copy-head-overwritten", "journal-left",
           "journal-head-overwritten", "wal-and-shm"]
_INSTALLS = [pytest.param("encrypted", marks=sqlcipher_only), "plaintext"]
#: The crash point tests/test_recovery_copy_sweeps_row580.py does not hold (its ten states have the other nine as files).
_ONLY_HERE = ["journal-head-overwritten"]


def _erase_as_the_panic_wipe_asks(data: Path) -> dict:
    """The erase the way ``panic_wipe`` calls it: its descriptors kept under the wipe's own generation, the holder check left
    to the caller, which runs it once its own pool is closed, then lets the descriptors go (here at once, not on a timer)."""
    generation = crypto_erase.new_hold_generation()
    try:
        report = crypto_erase.quick_crypto_erase(confirm=True, data_dir=data, hold_for_rescrub=True,
                                                 hold_generation=generation, settle=False)
        crypto_erase.rescrub_held(close=False, generation=generation)
        crypto_erase.finish_holder_check(report, generation)
    finally:
        crypto_erase.rescrub_held(close=True, generation=generation)
    crypto_erase.settle_removed(report)
    return report


_ROUTES = {"erase": _erase, "panic": _erase_as_the_panic_wipe_asks}


def _crash_state(data: Path, point: str, install: str) -> dict:
    """``<data>`` as a crash right after ``point`` of a recovery of ``seg-1.db`` leaves it: the segment and its hot journal, and
    ``corpus/recovery`` with what the recovery had made by then. Returns the copy files left (names) and whether the segment
    has evidence (a record entry naming its very file: only on an encrypted install)."""
    corpus = data / "corpus"
    corpus.mkdir(parents=True)
    seg = corpus / "seg-1.db"
    if install == "encrypted":
        _encrypted(data / "open_omniscience.db")
        _encrypted(seg)
        _segment_entry(data, seg)
    else:
        _plaintext(data / "open_omniscience.db")
        _plaintext(seg)
    body = seg.read_bytes()
    journal = body[: 2 * PAGE]  # the hot journal's page images: copies of the segment's own pages (and so of its salt)
    (corpus / "seg-1.db-journal").write_bytes(journal)
    rec = corpus / segment_open.RECOVERY_DIR
    rec.mkdir(mode=0o700)
    files: dict[str, bytes] = {}
    if point == "copy-partial":
        files[_COPY] = body[: len(body) // 2]
    elif point == "copy":
        files[_COPY] = body
    elif point == "journal-partial":
        files[_COPY], files[_JOURNAL] = body, journal[: len(journal) // 2]
    elif point in ("both", "journal-head-overwritten", "wal-and-shm"):
        files[_COPY], files[_JOURNAL] = body, journal
    elif point == "rolled-back":
        files[_COPY] = body
    elif point == "copy-head-overwritten":
        files[_COPY], files[_JOURNAL] = os.urandom(PAGE) + body[PAGE:], journal
    elif point == "journal-left":
        files[_JOURNAL] = journal
    elif point != "folder":  # pragma: no cover - a typo in the parametrize list
        raise AssertionError(point)
    if point == "journal-head-overwritten":
        del files[_COPY]
        files[_JOURNAL] = os.urandom(PAGE) + journal[PAGE:]
    if point == "wal-and-shm":
        files[_COPY + "-wal"] = body[: 3 * PAGE]
        files[_COPY + "-shm"] = b"plaintext-row" * 2000
    for name, content in files.items():
        (rec / name).write_bytes(content)
        os.chmod(rec / name, 0o600)
    return {"files": sorted(files), "proven": install == "encrypted"}


def _kept(data: Path, names: list[str]) -> dict[str, _Kept]:
    rec = data / "corpus" / segment_open.RECOVERY_DIR
    return {n: _Kept(rec / n) for n in names}


def _assert_rewritten_whole(name: str, kept: _Kept) -> None:
    after = kept.read()
    assert len(after) == len(kept.before), (name, "rewritten in place, never truncated: a short read would prove nothing")
    for mark in _MARKS:
        assert mark not in after, (name, mark)
    pages = [i for i in range(0, len(after), 4096) if after[i:i + 4096] == kept.before[i:i + 4096] and any(after[i:i + 4096])]
    assert not pages, (name, "a page kept its bytes", pages[:3])


def test_the_crash_points_use_only_names_every_sweep_knows():
    import re

    from src.safety import uninstall

    found = re.search(r'^CHK = re\.compile\(r"([^"]+)"\)', uninstall._WATCHER_SRC, re.M)
    assert found, "the uninstall's watcher still names a recovery copy"
    chk = re.compile(found.group(1))
    for n in (_COPY, _JOURNAL, _COPY + "-wal", _COPY + "-shm"):
        assert crypto_erase._RECOVERY_RE.match(n), n
        assert segment_open._COPY_RE.match(n) or segment_open._COPY_LOG_RE.match(n), n
        assert chk.fullmatch(n), n
    assert segment_open.RECOVERY_DIR == crypto_erase.RECOVERY_DIR == "recovery"
    assert '["corpus", "recovery"]' in uninstall._WATCHER_SRC


# ---------------------------------------------------------------- the panic wipe


@posix_only
@pytest.mark.parametrize("route", sorted(_ROUTES))
@pytest.mark.parametrize("install", _INSTALLS)
@pytest.mark.parametrize("point", _POINTS)
def test_the_panic_wipe_at_every_crash_point_of_a_recovery(tmp_path, point, install, route):
    data = tmp_path / "OOS data"
    state = _crash_state(data, point, install)
    kept = _kept(data, state["files"])
    try:
        report = _ROUTES[route](data)
        for name, k in kept.items():
            if name.endswith("-shm"):
                assert k.read() == bytes(len(k.before)), "a log index is written in zeros, never random"
            else:
                _assert_rewritten_whole(name, k)
    finally:
        for k in kept.values():
            k.close()
    seg = report["corpus_segments"]
    n = len(state["files"])
    assert seg["recovery_copies"] == n, seg
    assert seg["foreign"] == 0 and seg["left"] == 0, seg
    # only the segment with a record entry and its own journal are "destroyed" (rewritten whole, their segment proven); every copy
    # file, whatever its header, is "overwritten" (R815): a copy is never evidence, nor its folder or its name (R820/R823)
    assert seg["destroyed"] == (2 if state["proven"] else 0), seg
    assert seg["overwritten"] == n + (0 if state["proven"] else 2), seg
    assert seg["corpus"] in ("destroyed", "overwritten"), seg
    if install == "plaintext":
        assert seg["corpus"] == "overwritten", seg
    assert not data.exists(), "the copies, their folder (empty or not) and the data folder all go"
    text = json.dumps(report, default=str)
    assert "check.db" not in text and "recovery" not in text.replace("recovery_copies", ""), "counted, never named (R806)"


# ---------------------------------------------------------------- the uninstall


@posix_only
@pytest.mark.parametrize("install", _INSTALLS)
@pytest.mark.parametrize("point", _ONLY_HERE)
def test_the_uninstall_at_the_crash_point_the_other_file_lacks(tmp_path, point, install):
    data = tmp_path / "OOS data"
    state = _crash_state(data, point, install)
    kept = _kept(data, state["files"])
    try:
        log = _run_watcher(tmp_path, data)
        for name, k in kept.items():
            _assert_rewritten_whole(name, k)
    finally:
        for k in kept.values():
            k.close()
    assert not data.exists(), "the copies, their folder (empty or not) and the data folder all go"
    assert "check.db" not in log, "no copy is named in the audit log"


# ---------------------------------------------------------------- the unlock sweep


@pytest.fixture()
def corpus_at(monkeypatch, tmp_path):
    data = tmp_path / "OOS data"
    monkeypatch.setattr(segment_open, "corpus_folder", lambda: data / "corpus")
    return data


@posix_only
@pytest.mark.parametrize("point", _ONLY_HERE)
def test_the_unlock_sweep_at_the_crash_point_the_other_file_lacks(corpus_at, point):
    data = corpus_at
    state = _crash_state(data, point, "plaintext")
    seg = data / "corpus" / "seg-1.db"
    real = {p: p.read_bytes() for p in (seg, Path(f"{seg}-journal"))}
    kept = _kept(data, state["files"])
    try:
        removed = segment_open.sweep_recovery_leftovers()
        for name, k in kept.items():
            n = min(len(k.before), PAGE)
            assert k.read()[:n] != k.before[:n], (name, "page 1 (a journal's header) overwritten before the name went (R854 (4))")
    finally:
        for k in kept.values():
            k.close()
    assert removed == len(state["files"])
    assert not segment_open.recovery_folder().exists(), "the folder goes once it is empty"
    assert {p: p.read_bytes() for p in real} == real, "a leftover is never used: the real segment and its journal are untouched"


# ---------------------------------------------------------------- where the erase walks by path (Windows)


@pytest.mark.parametrize("point", _POINTS)
def test_where_the_erase_walks_by_path_every_copy_file_is_the_app_s_never_foreign(tmp_path, monkeypatch, point):
    """Without descriptor-relative calls the erase rewrites the whole corpus folder by path (steps 5b and 6), the recovery folder
    in it; it keeps the folder (its segments said "left") only when something in it is not the app's. A copy file at any crash
    point is the app's: counted with the segments, never foreign, so the folder is walked and removed."""
    data = tmp_path / "OOS data"
    _crash_state(data, point, "plaintext")
    scope_os(monkeypatch, crypto_erase, supports_dir_fd=set())  # as the erase sees it only (R351), never for the whole process
    out = crypto_erase._corpus_open(data, 1)
    assert out["state"] == "by_path", out
    assert out["foreign"] == 0 and out["left"] == 0, out
    (data / "corpus" / segment_open.RECOVERY_DIR / "notes.txt").write_bytes(b"not the app's")
    out = crypto_erase._corpus_open(data, 1)
    assert out["foreign"] == 1 and out["left"] > 0, "a name not the app's keeps the folder, its segments said left"
    shutil.rmtree(data)
