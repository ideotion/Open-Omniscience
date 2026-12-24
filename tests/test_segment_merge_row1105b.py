"""Row 1105 B (R1069): two small library parts joined into one, never losing, doubling or reviving an article.

- the joined library reads, row for row, and searches exactly as before, plaintext and encrypted;
- a crash after each step of the swap leaves a library whose every article is read once, at the next start, and which a
  backup carries once (R1069 (vi)); the join is undone before the registry changed and finished after;
- a delete that lands in either part while the new file is built, or is still pending, stops the swap (R1069 (iv));
- the joined part keeps the screening rule version; parts screened differently are not joined (R1069 (v));
- both old copies are overwritten and gone after the join, and named as retired copies until then (R1069 (vii)).
"""

from __future__ import annotations

import contextlib
import os
import random
import sqlite3
import time
from pathlib import Path

import pytest

import tests.test_search_golden_one_file_vs_split_row1083 as g
from src.database import segment_merge as sm
from src.database import segment_open, segment_write, segments
from src.database.segment_schema import SEGMENT_TABLES

_KEY = "correct horse battery staple 1105b"
_PER_PART = 40


@pytest.fixture(autouse=True)
def _clean():
    yield
    sm._HALTED.clear()
    segment_open.close_all()
    segment_open._UNANNOUNCED.clear()
    segment_open._REMOVED_COPIES.clear()


def _library(tmp_path: Path, monkeypatch, *, parts: int = 2, key: str | None = None, screened=("nav-soup-v2",)) -> sqlite3.Connection:
    con = g._store(tmp_path / "lib", monkeypatch)
    if key is not None:
        monkeypatch.setattr(segment_open, "_shared_is_encrypted", lambda: True)
    monkeypatch.setattr(segment_open, "start_background_open", lambda *_a, **_k: None)
    rng = random.Random(1105)
    g._insert_shared(con, [(None, a) for a in g._articles(rng, 5)])
    for n in range(parts):
        load = segment_write.open_bulk_load(con, key=key, size=1000)
        with load.transaction() as t:
            rows = g._articles(rng, _PER_PART)
            ids = t.add_articles(rows)
            t.add_rows("keyword_mentions", [m for i, a in zip(ids, rows, strict=True) for m in g._mentions(rng, i, a)])
        load.seal(screened_with=screened[n % len(screened)])
    return con


def _parts(con) -> list:
    return segment_open.SegmentSet.wanted(segments.registry(con))[::-1]


def _rows(con, key: str | None) -> dict[str, list]:
    """Every row of every part, the file-local row ids left out (they move for the absorbed part)."""
    out: dict[str, list] = {t: [] for t in SEGMENT_TABLES}
    for s in _parts(con):
        c = segment_open.open_segment(s, key=key)
        try:
            for t in SEGMENT_TABLES:
                cols = sm._columns(c, t)
                keep = [x for x in cols if t == "articles" or x != "id"]
                out[t] += [tuple(r) for r in c.execute(f"SELECT {', '.join(keep)} FROM {t}").fetchall()]  # noqa: S608
        finally:
            c.close()
    return {t: sorted(v, key=repr) for t, v in out.items()}


def _hits(con, key: str | None, word: str) -> list[int]:
    out: list[int] = []
    for s in _parts(con):
        c = segment_open.open_segment(s, key=key)
        try:
            out += [int(r[0]) for r in c.execute("SELECT rowid FROM article_fts WHERE article_fts MATCH ?", (word,))]
        finally:
            c.close()
    return sorted(out)


def _folder(tmp_path: Path) -> list[str]:
    return sorted(os.listdir(tmp_path / "lib" / "corpus"))


def _open_all(con, key: str | None) -> segment_open.SegmentSet:
    """What a start does after the settle: the leftover sweep, the parts opened, the retired copies removed."""
    segment_open.sweep_rewrite_leftovers()
    s = segment_open.SegmentSet(segments=segment_open.SegmentSet.wanted(segments.registry(con)))
    s.open_all(key=key)
    return s


def _merge(con, key: str | None = None, **kw):
    a, b = _parts(con)[:2]
    return sm.merge_pair(con, a, b, key=key, **kw)


@pytest.mark.parametrize("key", [None, _KEY])
def test_the_joined_library_holds_and_finds_exactly_what_the_parts_did(tmp_path, monkeypatch, key):
    con = _library(tmp_path, monkeypatch, parts=3, key=key)
    before, hits = _rows(con, key), {w: _hits(con, key, w) for w in ("harbour", "rail", "title:harbour", "har*")}
    a, b, c = _parts(con)
    assert hits["harbour"] and before["keyword_mentions"]

    done = _merge(con, key)

    assert (done.seg_no, done.absorbed, done.articles) == (a.seg_no, b.seg_no, 2 * _PER_PART)
    now = {s.seg_no: s for s in segments.registry(con)}
    assert (now[a.seg_no].id_lo, now[a.seg_no].id_hi, now[a.seg_no].state) == (a.id_lo, b.id_hi, "closed")
    assert now[b.seg_no].state == "merged"
    assert segments.ranges_overlap(segments.registry(con)) == []
    assert [s.seg_no for s in _parts(con)] == [a.seg_no, c.seg_no]
    assert _rows(con, key) == before
    assert {w: _hits(con, key, w) for w in hits} == hits
    assert sm.read_intent(con) is None

    opened = _open_all(con, key)
    try:
        assert opened.status()["unavailable"] == []
        assert _folder(tmp_path) == ["seg-1.db", "seg-3.db"], "both old copies are overwritten and gone"
        assert segment_open.earlier_copies()["removed"] == [], "the app's own join is not announced as a removed copy"
        if key is not None:
            assert (tmp_path / "lib/corpus/seg-1.db").read_bytes()[:15] != b"SQLite format 3"
    finally:
        opened.close()


def test_the_number_of_a_joined_part_is_never_given_out_again(tmp_path, monkeypatch):
    con = _library(tmp_path, monkeypatch)
    _merge(con)
    r = segments.reserve_segment(con, 10)
    assert r.seg_no == 3 and r.id_lo > max(s.id_hi or 0 for s in _parts(con))


# --- a crash after each step ------------------------------------------------------------------------------------------


class _Crash(BaseException):
    pass


@contextlib.contextmanager
def _crash_before(monkeypatch, nth: int):
    """The process dies just before the swap's ``nth`` durable step: that step and everything after it, the in-process
    settling and clean-up included, never happens."""
    n, dead = [0], [False]
    real = {k: getattr(sm, k) for k in ("_write", "_move", "_settle_locked")}
    discard = segment_open._discard_rewrite

    def counted(fn):
        def run(*a, **k):
            n[0] += 1
            if dead[0] or n[0] >= nth:
                dead[0] = True
                raise _Crash
            return fn(*a, **k)
        return run

    def settle(*a, **k):
        if dead[0]:
            raise _Crash
        return real["_settle_locked"](*a, **k)

    with monkeypatch.context() as m:
        m.setattr(sm, "_write", counted(real["_write"]))
        m.setattr(sm, "_move", counted(real["_move"]))
        m.setattr(sm, "_settle_locked", settle)
        m.setattr(segment_open, "_discard_rewrite", lambda *a, **k: True if dead[0] else discard(*a, **k))
        yield dead


# The durable steps in order: the intent, a set aside, the new file in place, the registry, b set aside, the intent gone.
@pytest.mark.parametrize(("nth", "outcome"), [
    (1, None), (2, "rolled_back"), (3, "rolled_back"), (4, "rolled_back"), (5, "finished"), (6, "finished"),
])
@pytest.mark.parametrize("key", [None, _KEY])
def test_a_crash_at_any_step_leaves_every_article_once(tmp_path, monkeypatch, key, nth, outcome):
    con = _library(tmp_path, monkeypatch, key=key)
    before, hits = _rows(con, key), _hits(con, key, "harbour")
    with _crash_before(monkeypatch, nth) as dead, pytest.raises(_Crash):
        _merge(con, key)
    assert dead[0]

    # A backup taken before the next start settles it: no article twice, and a part it cannot carry is said (never silent).
    from src.backup import segment_members

    half = segment_open.SegmentSet(segments=segment_open.SegmentSet.wanted(segments.registry(con)))
    half.open_all(key=key)
    monkeypatch.setattr(segment_open, "_CURRENT", half)
    monkeypatch.setattr(segment_members, "_registry_rows", lambda session=None: segments.file_manifest(con))
    monkeypatch.setattr(segment_members, "open_intents", lambda session=None: [])
    inv = segment_members.take_inventory()
    ids: list[int] = []
    for f in inv.files:
        with half.borrow(f.seg_no) as c:
            ids += [int(r[0]) for r in c.execute("SELECT id FROM articles")]
    assert len(ids) == len(set(ids))
    assert set(ids) == {r[0] for r in before["articles"]} or not inv.complete
    monkeypatch.setattr(segment_open, "_CURRENT", None)
    half.close()

    assert sm.settle(con, key=key) == outcome
    assert sm.settle(con, key=key) is None, "settled once"
    opened = _open_all(con, key)
    try:
        assert opened.status()["unavailable"] == []
        assert _rows(con, key) == before
        assert _hits(con, key, "harbour") == hits
        want = ["seg-1.db"] if outcome == "finished" else ["seg-1.db", "seg-2.db"]
        assert _folder(tmp_path) == want
    finally:
        opened.close()
    if outcome != "finished":
        _merge(con, key)  # and the next join of the same pair goes through
        assert _rows(con, key) == before


def test_a_failed_step_in_a_running_app_is_undone_at_once(tmp_path, monkeypatch):
    con = _library(tmp_path, monkeypatch)
    before = _rows(con, None)

    def refuse(*_a, **_k):
        raise sqlite3.OperationalError("disk I/O error")

    with monkeypatch.context() as m:
        m.setattr(sm, "_join_in_registry", refuse)
        with pytest.raises(sqlite3.OperationalError):
            _merge(con)
    assert _rows(con, None) == before and _folder(tmp_path) == ["seg-1.db", "seg-2.db"]
    assert sm.read_intent(con) is None


def test_a_file_the_record_does_not_name_is_never_moved_or_removed(tmp_path, monkeypatch):
    con = _library(tmp_path, monkeypatch)
    with _crash_before(monkeypatch, 4), pytest.raises(_Crash):
        _merge(con)
    folder = tmp_path / "lib" / "corpus"
    old = next(n for n in _folder(tmp_path) if ".old-" in n)
    raw = bytearray((folder / old).read_bytes())
    raw[-1] ^= 1
    (folder / old).write_bytes(raw)
    names = _folder(tmp_path)
    assert sm.settle(con) == "left"
    assert _folder(tmp_path) == names
    a, b = (s for s in segments.registry(con) if s.seg_no >= 1)
    with pytest.raises(sm.MergeRefused, match="unfinished"):
        sm.merge_pair(con, a, b)


# --- deletes ----------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("seg_no", [1, 2])
def test_an_article_deleted_while_the_new_file_is_built_never_comes_back(tmp_path, monkeypatch, seg_no):
    con = _library(tmp_path, monkeypatch)
    seg = next(s for s in _parts(con) if s.seg_no == seg_no)

    def delete_one():  # the last moment before the swap, when both files were read and the new one verified
        c = segment_write._open_read_write(seg, None)
        c.execute("DELETE FROM keyword_mentions WHERE article_id = ?", (seg.id_lo,))
        c.execute("DELETE FROM articles WHERE id = ?", (seg.id_lo,))
        c.close()

    with pytest.raises(sm.MergeRefused, match="changed"):
        _merge(con, quiet=delete_one)
    assert _folder(tmp_path) == ["seg-1.db", "seg-2.db"]
    assert seg.id_lo not in {r[0] for r in _rows(con, None)["articles"]}
    _merge(con)
    assert seg.id_lo not in {r[0] for r in _rows(con, None)["articles"]}
    assert len(_rows(con, None)["articles"]) == 2 * _PER_PART - 1


def test_a_pending_source_delete_blocks_a_join_before_and_at_the_swap(tmp_path, monkeypatch):
    con = _library(tmp_path, monkeypatch)
    pend = "INSERT INTO derived_meta (key, value, updated_at) VALUES ('segment_delete.source.7', '{}', '2026-12-24')"
    with pytest.raises(sm.MergeRefused, match="delete_pending"):
        _merge(con, quiet=lambda: con.execute(pend))
    with pytest.raises(sm.MergeRefused, match="delete_pending"):
        _merge(con)
    assert _folder(tmp_path) == ["seg-1.db", "seg-2.db"]


def test_a_delete_after_the_join_reaches_the_joined_part_only(tmp_path, monkeypatch):
    from sqlalchemy.orm import Session

    from src.database.segment_delete import segments_to_reach
    from tests._app_engine import app_sqlite_engine

    con = _library(tmp_path, monkeypatch)
    _merge(con)
    eng = app_sqlite_engine(tmp_path / "lib" / "open_omniscience.db")
    with Session(eng) as s:
        assert [x.seg_no for x in segments_to_reach(s)] == [1]
    eng.dispose()


# --- what is not joined -----------------------------------------------------------------------------------------------


def test_the_screening_rule_version_is_kept_and_mixed_ones_are_refused(tmp_path, monkeypatch):
    con = _library(tmp_path, monkeypatch, parts=3, screened=("nav-soup-v2", "nav-soup-v2", "nav-soup-v1"))
    _merge(con)
    c = segment_open.open_segment(_parts(con)[0])
    assert c.execute("SELECT screened_with FROM segment_meta").fetchall() == [("nav-soup-v2",)]
    c.close()
    with pytest.raises(sm.MergeRefused, match="screening"):
        _merge(con)


def test_a_part_with_no_screening_recorded_is_never_joined(tmp_path, monkeypatch):
    con = _library(tmp_path, monkeypatch, screened=(None,))
    with pytest.raises(sm.MergeRefused, match="screening"):
        _merge(con)


def test_no_room_refuses_before_anything_is_made(tmp_path, monkeypatch):
    con = _library(tmp_path, monkeypatch)
    monkeypatch.setattr(sm, "_SPARE_BYTES", 1 << 62)
    with pytest.raises(sm.MergeRefused, match="space"):
        _merge(con)
    assert _folder(tmp_path) == ["seg-1.db", "seg-2.db"]


def test_a_stop_while_building_leaves_nothing(tmp_path, monkeypatch):
    con = _library(tmp_path, monkeypatch)
    n = [0]

    def step(_k):
        n[0] += 1
        if n[0] > 3:
            raise sm.MergeStopped("stop")

    with pytest.raises(sm.MergeStopped):
        _merge(con, step=step)
    assert _folder(tmp_path) == ["seg-1.db", "seg-2.db"] and sm.read_intent(con) is None


def test_an_erase_that_began_stops_the_swap(tmp_path, monkeypatch):
    con = _library(tmp_path, monkeypatch)
    before = _rows(con, None)
    with pytest.raises(sm.MergeStopped):
        _merge(con, quiet=sm.halt)
    assert _rows(con, None) == before and _folder(tmp_path) == ["seg-1.db", "seg-2.db"]


def test_a_wrong_row_in_the_new_file_is_caught(tmp_path, monkeypatch):
    con = _library(tmp_path, monkeypatch)
    real = segment_write._part_lists

    def spoil(dest):
        real(dest)
        dest.execute("UPDATE keyword_mentions SET count = count + 1 WHERE id = (SELECT max(id) FROM keyword_mentions)")

    monkeypatch.setattr(segment_write, "_part_lists", spoil)
    with pytest.raises(sm.MergeRefused, match="verify_rows"):
        _merge(con)
    assert _folder(tmp_path) == ["seg-1.db", "seg-2.db"]


def test_the_sweep_at_a_reopen_leaves_a_join_in_progress_alone(tmp_path, monkeypatch):
    con = _library(tmp_path, monkeypatch)
    seen = []

    def step(_k):
        if not seen:
            segment_open.sweep_rewrite_leftovers()
            seen.append([n for n in _folder(tmp_path) if ".rw-" in n and not n.endswith("-journal")])

    _merge(con, step=step)
    assert len(seen[0]) == 1


def test_the_parts_picked_are_small_neighbours_with_the_fewest_articles():
    def s(n, state="closed"):
        return segments.Segment(n, f"seg-{n}.db", state, n * 1000, n * 1000 + 999)

    counts = {1: 90, 2: 20, 3: 10, 4: 500, 5: 10, 6: 5}
    reg = [segments.LEGACY_SEGMENT_0, *(s(n) for n in range(1, 7))]
    pick = lambda **k: (lambda p: p and (p[0].seg_no, p[1].seg_no))(sm.pick_pair(reg, counts, small=100, **k))  # noqa: E731
    assert pick() == (5, 6)
    assert pick(skip=frozenset({(5, 6)})) == (2, 3)
    reg[6] = s(6, "open")
    assert pick() == (2, 3)
    reg[2] = s(2, "merged")
    assert pick() == (1, 3), "a joined row is not a neighbour"
    reg[3] = s(3, "reserved")
    assert pick() is None, "a part being loaded lies between"


@pytest.mark.parametrize(("nth", "left"), [(3, ["seg-1.db", "seg-2.db"]), (4, ["seg-1.db", "seg-2.db"]), (5, ["seg-1.db"])])
def test_the_ordinary_start_settles_it_before_it_reads_the_parts(tmp_path, monkeypatch, nth, left):
    start = segment_open.start_background_open
    con = _library(tmp_path, monkeypatch)
    before = _rows(con, None)
    with _crash_before(monkeypatch, nth), pytest.raises(_Crash):
        _merge(con)
    path = tmp_path / "lib" / "open_omniscience.db"
    s = start(lambda: sqlite3.connect(path, check_same_thread=False))
    assert s._done.wait(30) and s.status()["unavailable"] == [] and s.opened() == [int(n[4:-3]) for n in left][::-1]
    deadline = time.monotonic() + 20
    while _folder(tmp_path) != left and time.monotonic() < deadline:  # the retired copies go once the parts are open
        time.sleep(0.05)
    assert _folder(tmp_path) == left and _rows(con, None) == before
