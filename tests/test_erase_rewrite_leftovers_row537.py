"""Row 537 (R871/R872, the coordinator's amendment): the panic wipe and the uninstall at every crash point of stage 8's per-segment
encryption (lane I's design note, section 3: after 0, C, 1 with a partial and a whole ``.rw-``, 2, 3, 4 and mid-5).

``corpus/`` holds the segments (``seg-<n>.db`` and its ``-wal``/``-shm``/``-journal``) and the names in
``segment_open.LEFTOVER_PATTERNS`` only: a rewrite in progress ``seg-<n>.db.rw-<16 hex>`` (ciphertext) and its ``-journal``, handled
like a segment's files, and a retired segment ``seg-<n>.db.old-<16 hex>``, which may be PLAINTEXT and partly overwritten already:
overwritten whole and said "overwritten" (R815), never "destroyed", since no record names it and neither its name nor its folder is
evidence (R820/R823). A leftover is never counted as foreign and never left; the pins go with the record, which the erase destroys.
Counts only, never a file name (R806).
"""
from __future__ import annotations

import ast
import json
import os
import re
from pathlib import Path

import pytest

from src.database import at_rest_state, segment_open
from src.database.connect import have_driver
from src.safety import crypto_erase, uninstall
from tests.test_erase_copies_r823 import _encrypted, _erase, _Kept, _plaintext, _segment_entry
from tests.test_erase_hard_links_r839 import _run_watcher

sqlcipher_only = pytest.mark.skipif(not have_driver(), reason="sqlcipher3 not installed")
posix_only = pytest.mark.skipif(os.name != "posix", reason="the segment sweep keeps descriptors through a folder handle (POSIX)")

_HEX = "0123456789abcdef"
_RW = f"seg-1.db.rw-{_HEX}"
_OLD = f"seg-1.db.old-{_HEX}"
_PLAIN_MARKS = (b"plaintext-row", b"SQLite format 3")


def _record_with_pins(data: Path, idents: list[tuple[int, int]]) -> Path:
    """The at-rest record as step 0 leaves it: the plaintext segments' pins (device, inode only: never page-1 bytes, R828). Lane I's
    field name is not on main yet; whatever it is, the pins live in this one file, and the erase destroys the file whole."""
    rec = data / at_rest_state.RECORD_NAME
    doc = json.loads(rec.read_text(encoding="utf-8")) if rec.exists() else {"version": 1, "stores": {}}
    doc["plaintext_pins"] = [{"seg_no": 1, "dev": d, "ino": i} for d, i in idents]
    rec.write_text(json.dumps(doc), encoding="utf-8")
    return rec


def _crash_state(data: Path, point: str) -> dict:
    """The corpus folder as a crash right after ``point`` leaves it. Returns the leftovers (name -> what it holds) and whether the
    segment ``seg-1.db`` has evidence (a record entry naming its very file)."""
    corpus = data / "corpus"
    corpus.mkdir(parents=True)
    main = data / "open_omniscience.db"
    seg = corpus / "seg-1.db"
    leftovers: dict[str, str] = {}
    proven = False
    if point == "0":
        _plaintext(main)
        _plaintext(seg)
    elif point == "C":
        _encrypted(main)
        _plaintext(seg)
    elif point in ("1-partial", "1-whole"):
        _encrypted(main)
        _plaintext(seg)
        _encrypted(corpus / _RW)
        if point == "1-partial":
            body = (corpus / _RW).read_bytes()
            (corpus / _RW).write_bytes(body[: len(body) // 2])
        (corpus / (_RW + "-journal")).write_bytes(os.urandom(8192))
        leftovers = {_RW: "ciphertext", _RW + "-journal": "journal"}
    elif point == "2":
        _encrypted(main)
        _plaintext(corpus / _OLD)
        _encrypted(corpus / _RW)
        leftovers = {_OLD: "plaintext", _RW: "ciphertext"}
    elif point in ("3", "4", "mid-5"):
        _encrypted(main)
        _plaintext(corpus / _OLD)
        _encrypted(seg)
        if point != "3":
            _segment_entry(data, seg)
            proven = True
        if point == "mid-5":
            old = corpus / _OLD
            body = old.read_bytes()
            half = len(body) // 2
            old.write_bytes(os.urandom(half) + body[half:])
        leftovers = {_OLD: "plaintext"}
    else:  # pragma: no cover - a typo in the parametrize list
        raise AssertionError(point)
    pinned = [(seg.stat().st_dev, seg.stat().st_ino)] if seg.exists() else []
    if (corpus / _OLD).exists():
        pinned.append(((corpus / _OLD).stat().st_dev, (corpus / _OLD).stat().st_ino))
    _record_with_pins(data, pinned)
    return {"leftovers": leftovers, "proven": proven, "seg": seg.exists()}


_POINTS = ["0", "C", "1-partial", "1-whole", "2", "3", "4", "mid-5"]


def _kept(data: Path) -> dict[str, _Kept]:
    corpus = data / "corpus"
    return {p.name: _Kept(p) for p in sorted(corpus.iterdir()) if p.is_file()}


def _assert_rewritten_whole(name: str, kept: _Kept) -> None:
    after = kept.read()
    assert len(after) == len(kept.before), (name, "rewritten in place, never truncated: a short read would prove nothing")
    for mark in _PLAIN_MARKS:
        assert mark not in after, (name, mark)
    pages = [i for i in range(0, len(after), 4096) if after[i:i + 4096] == kept.before[i:i + 4096] and any(after[i:i + 4096])]
    assert not pages, (name, "a page kept its bytes", pages[:3])


@posix_only
@sqlcipher_only
@pytest.mark.parametrize("point", _POINTS)
def test_the_panic_wipe_at_every_crash_point(tmp_path, point):
    data = tmp_path / "OOS data"
    state = _crash_state(data, point)
    kept = _kept(data)
    try:
        report = _erase(data)
        seg = report["corpus_segments"]
        for name in state["leftovers"]:
            _assert_rewritten_whole(name, kept[name])
        if not state["proven"] and "seg-1.db" in kept:
            _assert_rewritten_whole("seg-1.db", kept["seg-1.db"])  # without evidence a segment is rewritten whole, plaintext or not
    finally:
        for k in kept.values():
            k.close()
    assert seg["rewrite_leftovers"] == len(state["leftovers"]), seg
    assert seg["foreign"] == 0 and seg["left"] == 0, seg
    assert seg["destroyed"] == (1 if state["proven"] else 0), seg
    # every leftover, and every segment file without evidence, is "overwritten": a retired plaintext segment never "destroyed"
    assert seg["overwritten"] == len(state["leftovers"]) + (1 if state["seg"] and not state["proven"] else 0), seg
    assert seg["corpus"] == "overwritten", seg
    assert not data.exists(), "the record (and the pins in it), the leftovers and the folder all go"
    text = json.dumps(report, default=str)
    assert _HEX not in text and ".old-" not in text and ".rw-" not in text, "counted, never named (R806)"


@posix_only
@sqlcipher_only
@pytest.mark.parametrize("point", _POINTS)
def test_the_uninstall_at_every_crash_point(tmp_path, point):
    data = tmp_path / "OOS data"
    state = _crash_state(data, point)
    kept = _kept(data)
    try:
        log = _run_watcher(tmp_path, data)
        for name in state["leftovers"]:
            _assert_rewritten_whole(name, kept[name])
        if "seg-1.db" in kept:
            _assert_rewritten_whole("seg-1.db", kept["seg-1.db"])  # the uninstall rewrites a segment whole, evidence or not
    finally:
        for k in kept.values():
            k.close()
    assert not data.exists(), "the record (and the pins in it), the leftovers and the folder all go"
    assert _HEX not in log, "no file name in the audit log when nothing stops short (a reserve stop names the file by role, R734)"


@posix_only
def test_a_retired_plaintext_segment_is_overwritten_whole_never_destroyed_whatever_its_header(tmp_path, monkeypatch):
    """No header test, no record and no folder makes a leftover "destroyed": an encrypted-looking one is rewritten whole too."""
    import src.database.connect as connect_module

    monkeypatch.setattr(connect_module, "opened_with_key", lambda ident: True)
    data = tmp_path / "OOS data"
    corpus = data / "corpus"
    corpus.mkdir(parents=True)
    old = corpus / _OLD
    old.write_bytes(os.urandom(16384))
    kept = _Kept(old)
    try:
        report = _erase(data)
        after = kept.read()
    finally:
        kept.close()
    seg = report["corpus_segments"]
    assert seg["destroyed"] == 0 and seg["overwritten"] == 1 and seg["rewrite_leftovers"] == 1, seg
    assert after[4096:] != kept.before[4096:]


@posix_only
@pytest.mark.parametrize("name", [_OLD, _RW, _RW + "-journal"])
def test_a_leftover_with_a_second_name_is_never_written_and_said(tmp_path, name):
    """R840: no record names a leftover, so with another name somewhere it is never written (writing would reach that file)."""
    data = tmp_path / "OOS data"
    (data / "corpus").mkdir(parents=True)
    outside = tmp_path / "zq-operator-file.bin"
    outside.write_bytes(b"the operator's own file " * 300)
    before = outside.read_bytes()
    os.link(outside, data / "corpus" / name)
    report = _erase(data)
    assert outside.read_bytes() == before
    assert report["corpus_segments"]["left"] == 1 and report["corpus_segments"]["foreign"] == 0
    assert report["linked_files"]["refused"] == 1 and report["linked_files"]["written"] == 0
    assert crypto_erase._LINKED_REFUSED_SENTENCE.format(n=1) in report["limit"]


@posix_only
@pytest.mark.parametrize("name", [_OLD, _RW, _RW + "-journal"])
def test_the_watcher_says_a_leftover_with_a_second_name_was_left(tmp_path, name):
    data = tmp_path / "OOS data"
    (data / "corpus").mkdir(parents=True)
    outside = tmp_path / "zq-operator-file.bin"
    outside.write_bytes(b"the operator's own file " * 300)
    before = outside.read_bytes()
    os.link(outside, data / "corpus" / name)
    log = _run_watcher(tmp_path, data)
    assert outside.read_bytes() == before
    assert "copies that may hold articles and the salt of their key were left" in log and "(count: 1)" in log


@posix_only
def test_in_a_shared_folder_a_leftover_beside_no_named_segment_is_never_reached(tmp_path, monkeypatch):
    """R711: in a broad folder, a leftover is the app's only beside a segment a record names (as a recovery copy, R854)."""
    shared = tmp_path / "home"
    corpus = shared / "corpus"
    corpus.mkdir(parents=True)
    monkeypatch.setenv("OO_DATA_DIR", str(shared))
    (shared / "thesis.docx").write_bytes(b"years of work")
    theirs = corpus / _OLD
    theirs.write_bytes(b"another tool's file" * 500)
    before = theirs.read_bytes()
    report = _erase(shared)
    assert report["scope"] == "app-only"
    assert theirs.read_bytes() == before
    assert report["corpus_segments"]["overwritten"] == 0 and report["corpus_segments"]["foreign"] >= 1


@posix_only
@sqlcipher_only
def test_in_a_shared_folder_a_leftover_beside_a_named_segment_is_rewritten(tmp_path, monkeypatch):
    shared = tmp_path / "home"
    s1 = shared / "corpus" / "seg-1.db"
    _encrypted(s1)
    _segment_entry(shared, s1)
    old = shared / "corpus" / _OLD
    _plaintext(old)
    monkeypatch.setenv("OO_DATA_DIR", str(shared))
    (shared / "thesis.docx").write_bytes(b"years of work")
    kept = _Kept(old)
    try:
        report = _erase(shared)
        _assert_rewritten_whole(_OLD, kept)
    finally:
        kept.close()
    assert report["scope"] == "app-only"
    assert (shared / "thesis.docx").read_bytes() == b"years of work"
    assert report["corpus_segments"]["rewrite_leftovers"] == 1 and not old.exists()


# ---------------------------------------------------------------- one definition of the names


_NAMES = [
    "seg-1.db", "seg-1.db-wal", f"seg-1.db.rw-{_HEX}", f"seg-1.db.rw-{_HEX}-journal", f"seg-9999.db.old-{_HEX}",
    f"seg-0.db.old-{_HEX}", f"seg-10000.db.rw-{_HEX}", f"seg-1.db.old-{_HEX}-journal", f"seg-1.db.rw-{_HEX.upper()}",
    f"seg-1.db.rw-{_HEX[:-1]}", f"seg-1.db.old-{_HEX}0", f"seg-1.db.old-{_HEX}\n", f"seg-1.db.rw-{_HEX}-wal", "seg-1.check.db",
    f"x/seg-1.db.old-{_HEX}", f"seg-01.db.old-{_HEX}",
]


@pytest.mark.parametrize("name", _NAMES)
def test_the_erase_takes_the_leftover_names_from_lane_s_one_definition(name):
    lane_s = any(rx.match(name) for rx in segment_open.LEFTOVER_PATTERNS)
    assert (crypto_erase._leftover_match(name) is not None) == lane_s, name
    assert crypto_erase._SEGMENT_RE.match(name) is None or not lane_s, "a leftover is never a segment"


@pytest.mark.parametrize("name", _NAMES)
def test_the_uninstall_s_copy_of_the_leftover_names_matches_lane_s(name):
    """The generated uninstall script cannot import the app, so it carries its own copy: pinned to lane S's here."""
    src = uninstall._WATCHER_SRC
    m = re.search(r'^LEFT = re\.compile\((r".*?")\)', src, re.M)
    assert m is not None
    left = re.compile(ast.literal_eval(m.group(1)))
    lane_s = any(rx.match(name) for rx in segment_open.LEFTOVER_PATTERNS)
    assert (left.fullmatch(name) is not None) == lane_s, name
