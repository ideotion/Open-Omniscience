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
import threading
import time
from pathlib import Path

import pytest

import tests.test_search_golden_one_file_vs_split_row1083 as g
from src.database import segment_merge as sm
from src.database import segment_open, segment_write, segments
from src.database.segment_schema import SEGMENT_TABLES
from tests.os_scope import scope_os

_KEY = "correct horse battery staple 1105b"
_PER_PART = 40
_WHEN = "2026-03-04 05:06:07.000008"
#: Every other table of a part, with values a careless copy would change: a NUL in a text, a float, a date with microseconds.
_OTHER_ROWS = {
    "article_mentioned_dates": lambda i: {"article_id": i, "mentioned_on": "2026-01-02", "precision": "day", "status": "deduced",
                                          "confidence": 0.1, "snippet": f"on\x00day {i}", "created_at": _WHEN},
    "article_mentioned_places": lambda i: {"article_id": i, "name": f"Ystad {i}", "mentions": 2, "lat": 55.4297, "lon": -0.0},
    "article_entities": lambda i: {"article_id": i, "name": f"Name {i}", "entity_class": "person", "mentions": 1},
    "article_index_stamps": lambda i: {"article_id": i, "engine": "e1", "inputs": f"in{i}", "stage_version": 3},
    "article_www_stamps": lambda i: {"article_id": i, "engine": "e2", "inputs": f"in{i}"},
    "article_links": lambda i: {"article_id": i, "url": f"https://x.test/{i}", "normalized_url": f"x.test/{i}", "position": i},
}


@pytest.fixture(autouse=True)
def _clean():
    yield
    sm._HALTED.clear()
    segment_open.close_all()
    segment_open._UNANNOUNCED.clear()
    segment_open._REMOVED_COPIES.clear()


def _library(tmp_path: Path, monkeypatch, *, parts: int = 2, key: str | None = None, screened=("nav-soup-v2",)) -> sqlite3.Connection:
    con = g._store(tmp_path / "lib", monkeypatch)
    monkeypatch.setattr(sm, "_READ_GAP_S", 0.0)  # the tests read a part and join it at once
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
            for table, make in _OTHER_ROWS.items():
                t.add_rows(table, [make(i) for i in ids[n:]])  # a different number in each part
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


def _title_ids(con, key: str | None) -> list[int]:
    out: list[int] = []
    for s in _parts(con):
        c = segment_open.open_segment(s, key=key)
        out += [int(r[0]) for r in c.execute(f"SELECT id FROM {sm._TITLES}")]  # noqa: S608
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
    assert hits["harbour"] and all(before[t] for t in SEGMENT_TABLES)
    titles = _title_ids(con, key)

    done = _merge(con, key)

    assert (done.seg_no, done.absorbed, done.articles) == (a.seg_no, b.seg_no, 2 * _PER_PART)
    now = {s.seg_no: s for s in segments.registry(con)}
    assert (now[a.seg_no].id_lo, now[a.seg_no].id_hi, now[a.seg_no].state) == (a.id_lo, b.id_hi, "closed")
    assert now[b.seg_no].state == "merged"
    assert segments.ranges_overlap(segments.registry(con)) == []
    assert [s.seg_no for s in _parts(con)] == [a.seg_no, c.seg_no]
    assert _rows(con, key) == before
    assert {w: _hits(con, key, w) for w in hits} == hits
    assert titles and _title_ids(con, key) == titles
    j = segment_open.open_segment(_parts(con)[0], key=key)
    assert j.execute("PRAGMA foreign_key_check").fetchall() == [] and j.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
    j.close()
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
    (folder / old).write_bytes((folder / "seg-2.db").read_bytes())  # a whole part of this library, and not part 1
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
        for t in SEGMENT_TABLES[1:]:
            c.execute(f"DELETE FROM {t} WHERE article_id = ?", (seg.id_lo,))  # noqa: S608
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
    _open_all(con, None).close()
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

    counts = {1: 35, 2: 20, 3: 10, 4: 500, 5: 10, 6: 5}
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


def test_a_big_part_is_not_copied_again_for_every_small_one():
    def s(n):
        return segments.Segment(n, f"seg-{n}.db", "closed", n * 1000, n * 1000 + 999)

    few = [s(1), s(2)]
    assert sm.pick_pair(few, {1: 90, 2: 10}, small=100) is None, "nine to one, and few parts"
    assert sm.pick_pair(few, {1: 90, 2: 23}, small=100) == (few[0], few[1])
    many = [s(n) for n in range(1, sm.MANY_PARTS + 2)]
    counts = {n: 90 if n % 2 else 10 for n in range(1, len(many) + 1)}
    assert sm.pick_pair(many, counts, small=1000) == (many[0], many[1]), "too many parts: any two neighbours"
    # 200 imports of 1,000 articles, a look after each: every article is copied a bounded number of times.
    sizes, copied = [], 0
    for _ in range(200):
        sizes.append(1000)
        while True:
            reg = [s(n + 1) for n in range(len(sizes))]
            pair = sm.pick_pair(reg, {n + 1: v for n, v in enumerate(sizes)})
            if pair is None:
                break
            i = pair[0].seg_no - 1
            copied += sizes[i] + sizes[i + 1]
            sizes[i:i + 2] = [sizes[i] + sizes[i + 1]]
    assert len(sizes) <= sm.MANY_PARTS + 1 and copied < 200_000 * 12, (sizes, copied)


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


# --- what another server, or a write that did not end, does meanwhile -------------------------------------------------


def _before_begin(monkeypatch, do):
    """``do()`` runs once, just before the swap's first write transaction begins: another server's last chance to commit."""
    real, ran = segments._begin, []

    def begin(con):
        if not ran:
            ran.append(1)
            do()
        real(con)

    monkeypatch.setattr(segments, "_begin", begin)


@pytest.mark.parametrize("key", [None, _KEY])
def test_a_delete_of_another_server_just_before_the_record_is_seen(tmp_path, monkeypatch, key):
    con = _library(tmp_path, monkeypatch, key=key)
    seg = _parts(con)[1]

    def delete_one():
        c = segment_write._open_read_write(seg, key)
        c.execute("DELETE FROM article_links WHERE article_id = ?", (seg.id_lo,))
        c.execute("DELETE FROM articles WHERE id = ?", (seg.id_lo,))
        c.close()

    _before_begin(monkeypatch, delete_one)
    with pytest.raises(sm.MergeRefused, match="changed"):
        _merge(con, key)
    assert _folder(tmp_path) == ["seg-1.db", "seg-2.db"] and sm.read_intent(con) is None
    assert seg.id_lo not in {r[0] for r in _rows(con, key)["articles"]}


def test_a_source_delete_recorded_during_the_renames_undoes_the_join(tmp_path, monkeypatch):
    con = _library(tmp_path, monkeypatch)
    before, real, n = _rows(con, None), sm._move, [0]

    def move(*a):
        real(*a)
        n[0] += 1
        if n[0] == 2:
            other = sqlite3.connect(tmp_path / "lib" / "open_omniscience.db")
            other.execute("INSERT INTO derived_meta (key, value, updated_at) VALUES ('segment_delete.source.7', '{}', '2026-12-24')")
            other.commit()
            other.close()

    monkeypatch.setattr(sm, "_move", move)
    with pytest.raises(sm.MergeRefused, match="delete_pending"):
        _merge(con)
    assert _folder(tmp_path) == ["seg-1.db", "seg-2.db"] and _rows(con, None) == before and sm.read_intent(con) is None


@pytest.mark.parametrize("name", ["seg-1.db-journal", "seg-2.db-journal", "seg-1.db-wal", "seg-2.db-shm"])
def test_a_side_file_of_a_write_that_did_not_end_stops_the_swap(tmp_path, monkeypatch, name):
    con = _library(tmp_path, monkeypatch)
    side = tmp_path / "lib" / "corpus" / name
    with pytest.raises(sm.MergeRefused, match="changed"):
        _merge(con, quiet=lambda: side.write_bytes(b"x" * 512))
    side.unlink()
    assert _folder(tmp_path) == ["seg-1.db", "seg-2.db"]


def test_an_encrypt_that_did_not_end_blocks_a_join(tmp_path, monkeypatch):
    from src.database.encrypt_segments import PIN_KEY

    con = _library(tmp_path, monkeypatch)
    con.execute("INSERT INTO derived_meta (key, value, updated_at) VALUES (?, '{}', '2026-12-24')", (PIN_KEY + "seg-1.db",))
    with pytest.raises(sm.MergeRefused, match="encrypt_pending"):
        _merge(con)


def test_a_live_neighbour_that_joins_is_left_alone(tmp_path, monkeypatch):
    from src.database import corpus_lease

    con = _library(tmp_path, monkeypatch)
    with _crash_before(monkeypatch, 2), pytest.raises(_Crash):  # both parts in place: the sweep would take the new file
        _merge(con)
    names = _folder(tmp_path)
    monkeypatch.setattr(corpus_lease, "_scan", lambda: [("part-merge", Path("x"), {}, "alive")])
    assert sm.settle(con) == "left" and segment_open.sweep_rewrite_leftovers() == 0 and _folder(tmp_path) == names
    monkeypatch.setattr(corpus_lease, "_scan", lambda: [("part-merge", Path("x"), None, "unknown")])
    assert sm.settle(con) == "rolled_back", "a lease nobody can judge never keeps a part unread"


# --- a step that cannot be proved -------------------------------------------------------------------------------------


def test_a_joined_part_that_does_not_open_is_undone(tmp_path, monkeypatch):
    con = _library(tmp_path, monkeypatch)
    before, a, b = _rows(con, None), *_parts(con)
    real = segment_open.open_segment

    def refuse(seg, **k):
        if (seg.seg_no, seg.id_hi) == (a.seg_no, b.id_hi):
            raise segment_open.SegmentUnavailable("part 1 does not open", "unreadable")
        return real(seg, **k)

    with monkeypatch.context() as m:
        m.setattr(segment_open, "open_segment", refuse)
        with pytest.raises(segment_open.SegmentUnavailable):
            _merge(con)
    assert _folder(tmp_path) == ["seg-1.db", "seg-2.db"] and _rows(con, None) == before and sm.read_intent(con) is None


def test_a_swap_left_unfinished_is_never_reported_as_a_join(tmp_path, monkeypatch):
    con = _library(tmp_path, monkeypatch)
    before = _rows(con, None)
    with monkeypatch.context() as m:
        m.setattr(sm, "_settle_locked", lambda *_a, **_k: "left")
        with pytest.raises(sm.MergeUnfinished):
            _merge(con)
    assert sm.settle(con) == "finished" and _rows(con, None) == before


def test_the_only_good_copy_is_not_deleted_and_its_record_not_dropped(tmp_path, monkeypatch):
    con = _library(tmp_path, monkeypatch)
    with _crash_before(monkeypatch, 4), pytest.raises(_Crash):
        _merge(con)
    path = tmp_path / "lib" / "open_omniscience.db"
    monkeypatch.setattr(segment_open, "_shared_read_only", lambda: sqlite3.connect(path))
    old = next(n for n in _folder(tmp_path) if ".old-" in n)
    assert segment_open.delete_earlier_copy(old, alone_acknowledged=True) == {"removed": False, "reason": "busy"}
    (tmp_path / "lib" / "corpus" / old).unlink()  # by other means
    names = _folder(tmp_path)
    assert sm.settle(con) == "left" and _folder(tmp_path) == names and sm.read_intent(con) is not None


def test_no_join_beside_an_old_copy(tmp_path, monkeypatch):
    con = _library(tmp_path, monkeypatch, parts=3)
    _merge(con)
    with pytest.raises(sm.MergeRefused, match="copies_left"):
        _merge(con)
    _open_all(con, None).close()
    _merge(con)
    _open_all(con, None).close()
    assert _folder(tmp_path) == ["seg-1.db"]


def test_a_build_that_writes_no_part_leaves_an_interrupted_join_alone(tmp_path, monkeypatch):
    con = _library(tmp_path, monkeypatch)
    with _crash_before(monkeypatch, 4), pytest.raises(_Crash):
        _merge(con)
    names = _folder(tmp_path)
    monkeypatch.setattr(segment_open, "SEGMENT_WRITES_ENABLED", False)
    assert sm.settle(con) == "left" and _folder(tmp_path) == names


def test_an_erase_that_begins_while_a_join_is_undone_stops_the_renames(tmp_path, monkeypatch):
    con = _library(tmp_path, monkeypatch)
    with _crash_before(monkeypatch, 4), pytest.raises(_Crash):
        _merge(con)
    names, real = _folder(tmp_path), sm._whole_digest

    def digest(*a, **k):
        got = real(*a, **k)
        sm._HALTED.set()
        return got

    monkeypatch.setattr(sm, "_whole_digest", digest)
    with pytest.raises(sm.MergeStopped):
        sm.settle(con)
    assert _folder(tmp_path) == names


def test_a_stop_lost_inside_a_long_statement_still_ends_the_join(tmp_path, monkeypatch):
    """The reason lasted a moment, inside the search lists' own statement, whose failure a seal takes as "no lists"."""
    con = _library(tmp_path, monkeypatch)
    in_lists, raised, real = [False], [], segment_write._part_lists

    def lists(dest):
        in_lists[0] = True
        try:
            real(dest)
            dest.execute("WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n WHERE i < 200000) SELECT max(i) FROM n").fetchall()
        except sqlite3.OperationalError:
            pass  # as the seal does
        finally:
            in_lists[0] = False

    def step(_n):
        if in_lists[0] and not raised:
            raised.append(1)
            raise sm.MergeStopped("stop")

    monkeypatch.setattr(segment_write, "_part_lists", lists)
    with pytest.raises(sm.MergeStopped):
        _merge(con, step=step)
    assert raised and _folder(tmp_path) == ["seg-1.db", "seg-2.db"]


def test_an_emptied_title_index_is_caught(tmp_path, monkeypatch):
    con = _library(tmp_path, monkeypatch)
    real = segment_write._part_lists

    def spoil(dest):
        real(dest)
        dest.execute(f"DELETE FROM {sm._TITLES}")  # noqa: S608

    monkeypatch.setattr(segment_write, "_part_lists", spoil)
    with pytest.raises(sm.MergeRefused, match="verify_index"):
        _merge(con)


def test_the_pages_of_very_long_rows_are_short(tmp_path, monkeypatch):
    con = _library(tmp_path, monkeypatch)
    before = _rows(con, None)
    monkeypatch.setattr(sm, "_PAGE", 16)
    monkeypatch.setattr(sm, "_PAGE_BYTES", 2000)
    c = segment_open.open_segment(_parts(con)[0])
    sizes = [len(p) for p in sm._pages(c, "articles", sm._columns(c, "articles"))]
    c.close()
    assert sizes[0] == 16 and sizes[-1] < 16 and sum(sizes) == _PER_PART
    _merge(con)
    assert _rows(con, None) == before


# --- an erase over an interrupted join (R1069 (vii)) ------------------------------------------------------------------


@pytest.mark.skipif(os.name != "posix", reason="the segment sweep keeps descriptors through a folder handle (POSIX)")
@pytest.mark.parametrize("nth", [2, 3, 4, 5, 6])
@pytest.mark.parametrize("app_only", [False, True])
def test_an_erase_reaches_every_file_of_an_interrupted_join(tmp_path, monkeypatch, nth, app_only):
    from src.safety import crypto_erase

    con = _library(tmp_path, monkeypatch, key=_KEY)
    with _crash_before(monkeypatch, nth), pytest.raises(_Crash):
        _merge(con, _KEY)
    con.close()
    segment_open.close_all()
    lib = tmp_path / "lib"
    if app_only:
        (lib / "thesis.docx").write_bytes(b"years of work")
    else:
        from src.safety import data_scope

        monkeypatch.setattr(data_scope, "chosen_by_app", lambda _base: True)
    held = {n: open(lib / "corpus" / n, "rb") for n in _folder(tmp_path)}  # noqa: SIM115 - read after the names are gone
    was = {n: os.pread(f.fileno(), 4096, 0) for n, f in held.items()}
    try:
        report = crypto_erase.quick_crypto_erase(confirm=True, data_dir=lib)
        assert (report["scope"] == "app-only") is app_only
        for n, f in held.items():
            assert os.pread(f.fileno(), 4096, 0) != was[n], (n, "its first page is overwritten")
        assert report["corpus_segments"]["foreign"] == 0 and report["corpus_segments"]["left"] == 0
        left = _folder(tmp_path) if (lib / "corpus").exists() else []
        assert left == []
        assert not app_only or (lib / "thesis.docx").read_bytes() == b"years of work"
    finally:
        for f in held.values():
            f.close()


@pytest.mark.skipif(os.name != "posix", reason="the segment sweep keeps descriptors through a folder handle (POSIX)")
def test_a_joined_part_that_could_not_be_recorded_keeps_the_copy_that_names_it(tmp_path, monkeypatch):
    from src.safety import crypto_erase

    con = _library(tmp_path, monkeypatch, key=_KEY)
    before = _rows(con, _KEY)

    def full(*_a, **_k):
        raise OSError("No space left on device")

    with monkeypatch.context() as m:
        m.setattr(segment_open, "record_keyed", full)
        with pytest.raises(sm.MergeUnfinished):
            _merge(con, _KEY)
        assert sm.settle(con, key=_KEY) == "left"
    _open_all(con, _KEY).close()
    assert any(".old-" in n for n in _folder(tmp_path)), "the copy the record still names is not swept"
    assert _rows(con, _KEY) == before
    con.close()
    segment_open.close_all()
    lib = tmp_path / "lib"
    (lib / "thesis.docx").write_bytes(b"years of work")
    report = crypto_erase.quick_crypto_erase(confirm=True, data_dir=lib)
    assert report["scope"] == "app-only" and report["corpus_segments"]["foreign"] == report["corpus_segments"]["left"] == 0
    assert not (lib / "corpus").exists() or _folder(tmp_path) == []


@pytest.mark.skipif(os.name != "posix", reason="the segment sweep keeps descriptors through a folder handle (POSIX)")
def test_retired_names_no_record_vouches_for_are_never_opened_by_the_first_look(tmp_path, monkeypatch):
    from src.safety import crypto_erase

    con = _library(tmp_path, monkeypatch, key=_KEY)
    con.close()
    corpus = tmp_path / "lib" / "corpus"
    for n in range(40):
        (corpus / f"seg-1.db.old-{n:016x}").write_bytes(b"x" * 64)
    from src.database import at_rest_state

    raw = (tmp_path / "lib" / at_rest_state.RECORD_NAME).read_bytes()
    assert at_rest_state.recorded_identity(raw, "corpus:seg-1") == (
        (corpus / "seg-1.db").stat().st_dev, (corpus / "seg-1.db").stat().st_ino)
    dfd = os.open(corpus, os.O_RDONLY)
    try:
        assert crypto_erase._named_set_aside(dfd, 987654, os.listdir(corpus), [raw]) == set()
        assert crypto_erase.held_count(987654) == 0
    finally:
        os.close(dfd)


# --- second round of reads --------------------------------------------------------------------------------------------


def test_the_parts_are_opened_again_after_the_write_gate_is_let_go(tmp_path, monkeypatch):
    from src.database.writer import write_gate

    con = _library(tmp_path, monkeypatch)
    held = []
    monkeypatch.setattr(segment_open, "start_background_open", lambda *_a, **_k: held.append((write_gate.held_by_current_thread(), segment_open.starting())))
    _merge(con)
    assert held == [(False, True)] and segment_open.starting() is False, "and it was counted from before the gate was let go"


def test_a_stop_asked_at_the_last_moment_changes_nothing(tmp_path, monkeypatch):
    con = _library(tmp_path, monkeypatch)
    with pytest.raises(sm.MergeStopped):
        _merge(con, stopping=lambda: True)
    assert _folder(tmp_path) == ["seg-1.db", "seg-2.db"] and sm.read_intent(con) is None


def test_a_start_that_is_running_is_not_waited_for_with_the_gate(tmp_path, monkeypatch):
    con = _library(tmp_path, monkeypatch)
    monkeypatch.setattr(segment_open, "starting", lambda: True)
    with pytest.raises(sm.MergeRefused, match="busy"):
        _merge(con)


def test_another_writer_on_the_shared_file_is_busy_not_a_fault(tmp_path, monkeypatch):
    con = _library(tmp_path, monkeypatch)
    con.execute("PRAGMA busy_timeout = 50")
    other = sqlite3.connect(tmp_path / "lib" / "open_omniscience.db", isolation_level=None)
    with pytest.raises(sm.MergeRefused, match="busy"):
        _merge(con, quiet=lambda: other.execute("BEGIN IMMEDIATE"))
    other.execute("ROLLBACK")
    other.close()
    assert _folder(tmp_path) == ["seg-1.db", "seg-2.db"] and sm.read_intent(con) is None


@pytest.mark.parametrize("fail", ["registry", "record"])
def test_a_swap_that_fails_and_cannot_be_settled_says_so(tmp_path, monkeypatch, fail):
    con = _library(tmp_path, monkeypatch)
    before = _rows(con, None)

    def broken(*_a, **_k):
        raise sqlite3.OperationalError("disk I/O error")

    with monkeypatch.context() as m:
        if fail == "registry":
            m.setattr(sm, "_join_in_registry", broken)
            m.setattr(sm, "_settle_locked", lambda *_a, **_k: "left")
        else:
            m.setattr(sm, "_drop_intent", broken)
        with pytest.raises(sm.MergeUnfinished):
            _merge(con)
    assert sm.settle(con) == ("rolled_back" if fail == "registry" else "finished")
    _open_all(con, None).close()
    assert _rows(con, None) == before


def test_a_joined_part_spoilt_before_the_finish_keeps_both_old_files(tmp_path, monkeypatch):
    con = _library(tmp_path, monkeypatch)
    with _crash_before(monkeypatch, 5), pytest.raises(_Crash):
        _merge(con)
    (tmp_path / "lib" / "corpus" / "seg-1.db").write_bytes(b"\0" * 65536)
    names = _folder(tmp_path)
    assert sm.settle(con) == "left"
    _open_all(con, None).close()
    assert _folder(tmp_path) == names and len(names) == 3


def test_another_file_at_the_retired_name_is_never_removed(tmp_path, monkeypatch):
    con = _library(tmp_path, monkeypatch)
    with _crash_before(monkeypatch, 5), pytest.raises(_Crash):
        _merge(con)
    old = next(n for n in _folder(tmp_path) if ".old-" in n)
    (tmp_path / "lib" / "corpus" / old).write_bytes(b"somebody's file" * 100)
    assert sm.settle(con) == "finished"
    _open_all(con, None).close()
    assert _folder(tmp_path) == ["seg-1.db", old]


def test_an_erase_that_begins_after_the_last_look_stops_the_first_rename(tmp_path, monkeypatch):
    con = _library(tmp_path, monkeypatch)
    with _crash_before(monkeypatch, 4), pytest.raises(_Crash):
        _merge(con)
    names, real, n = _folder(tmp_path), sm._whole_digest, [0]

    def digest(*a, **k):
        got = real(*a, **k)
        n[0] += 1
        if n[0] == 2:
            sm._HALTED.set()
        return got

    monkeypatch.setattr(sm, "_whole_digest", digest)
    with pytest.raises(sm.MergeStopped):
        sm.settle(con)
    assert n[0] == 2 and _folder(tmp_path) == names and sm.read_intent(con) is not None


def test_an_undo_sees_that_another_server_went_on_with_the_join(tmp_path, monkeypatch):
    con = _library(tmp_path, monkeypatch)
    before = _rows(con, None)
    with _crash_before(monkeypatch, 4), pytest.raises(_Crash):
        _merge(con)
    names, real, done = _folder(tmp_path), sm._whole_digest, []

    def digest(*a, **k):
        got = real(*a, **k)
        if not done:
            done.append(1)
            other = sqlite3.connect(tmp_path / "lib" / "open_omniscience.db", isolation_level=None)
            sm._join_in_registry(other, sm.read_intent(other), 9)
            other.close()
        return got

    monkeypatch.setattr(sm, "_whole_digest", digest)
    assert sm.settle(con) == "left" and _folder(tmp_path) == names
    assert sm.settle(con) == "finished"
    con.execute("UPDATE corpus_segments SET generation = NULL")
    assert _rows(con, None) == before


@pytest.mark.parametrize("key", [None, _KEY])
def test_a_part_set_aside_with_a_delete_just_committed_to_it_goes_back(tmp_path, monkeypatch, key):
    from src.database.connect import connect

    con = _library(tmp_path, monkeypatch, key=key)
    gone = _parts(con)[0].id_lo
    with _crash_before(monkeypatch, 4), pytest.raises(_Crash):
        _merge(con, key)
    old = tmp_path / "lib" / "corpus" / next(n for n in _folder(tmp_path) if ".old-" in n)
    c = connect(old, key=key) if key else sqlite3.connect(old)
    for t in SEGMENT_TABLES[1:]:
        c.execute(f"DELETE FROM {t} WHERE article_id = ?", (gone,))  # noqa: S608
    c.commit()
    c.close()
    assert sm.settle(con, key=key) == "rolled_back"
    _open_all(con, key).close()
    assert _folder(tmp_path) == ["seg-1.db", "seg-2.db"]
    assert gone not in {r[0] for r in _rows(con, key)["article_index_stamps"]}


@pytest.mark.parametrize("when", ["listed", "copied"])
def test_a_backup_copy_of_a_part_replaced_meanwhile_is_said_not_backed_up(tmp_path, when):
    from types import SimpleNamespace

    from src.backup import segment_members

    part = tmp_path / "seg-1.db"
    part.write_bytes(os.urandom(3 * segment_members._COPY_CHUNK))
    st = part.lstat()
    f = segment_members.SegmentFile(1, part, {"member": "m1", "articles": 7}, (st.st_dev, st.st_ino) if when == "listed" else None)
    inv = SimpleNamespace(files=[f], not_backed_up=[])
    n = [0]

    def meanwhile():
        n[0] += 1
        if n[0] == 2 and when == "copied":
            with contextlib.suppress(PermissionError):  # Windows keeps the name of an open file: nothing can replace it
                part.rename(tmp_path / "old")
                part.write_bytes(b"new")
        return False

    if when == "listed":
        part.rename(tmp_path / "old")
        part.write_bytes(b"new")
    segment_members.copy_files(inv, tmp_path / "into", should_stop=meanwhile)
    if (tmp_path / "old").exists():
        assert inv.files == [] and inv.not_backed_up == [{"seg_no": 1, "reason": "unreadable", "articles": 7}]
        assert os.listdir(tmp_path / "into") == []


# --- third round of reads ---------------------------------------------------------------------------------------------


def _drop_article(path, article_id):
    c = sqlite3.connect(path)
    for t in SEGMENT_TABLES[1:]:
        c.execute(f"DELETE FROM {t} WHERE article_id = ?", (article_id,))  # noqa: S608
    c.commit()
    c.close()


@pytest.mark.parametrize("seg_no", [1, 2])
@pytest.mark.parametrize("moment", ["after the record", "after the first rename"])
def test_another_servers_delete_that_ends_during_the_renames_undoes_the_join(tmp_path, monkeypatch, seg_no, moment):
    con = _library(tmp_path, monkeypatch)
    gone = _parts(con)[seg_no - 1].id_lo
    corpus, real, done = tmp_path / "lib" / "corpus", {"write": sm._write, "move": sm._move}, []

    def delete():
        if not done:
            done.append(1)
            name = "seg-2.db" if seg_no == 2 else next((n for n in _folder(tmp_path) if ".old-" in n), "seg-1.db")
            _drop_article(corpus / name, gone)

    def write(*a):
        real["write"](*a)
        if moment == "after the record":
            delete()

    def move(*a):
        real["move"](*a)
        if moment != "after the record":
            delete()

    monkeypatch.setattr(sm, "_write", write)
    monkeypatch.setattr(sm, "_move", move)
    with pytest.raises(sm.MergeRefused, match="changed"):
        _merge(con)
    assert done and _folder(tmp_path) == ["seg-1.db", "seg-2.db"] and sm.read_intent(con) is None
    _open_all(con, None).close()
    assert gone not in {r[0] for r in _rows(con, None)["article_index_stamps"]}


def test_a_library_without_its_at_rest_record_still_finishes_a_join(tmp_path, monkeypatch):
    from src.database import at_rest_state

    con = _library(tmp_path, monkeypatch, key=_KEY)
    before = _rows(con, _KEY)
    (tmp_path / "lib" / at_rest_state.RECORD_NAME).unlink()
    _merge(con, _KEY)
    assert sm.read_intent(con) is None and [s.seg_no for s in _parts(con)] == [1]
    _open_all(con, _KEY).close()
    assert _rows(con, _KEY) == before


def test_a_shared_file_whose_encryption_cannot_be_read_retires_nothing(tmp_path, monkeypatch):
    con = _library(tmp_path, monkeypatch)
    with _crash_before(monkeypatch, 5), pytest.raises(_Crash):
        _merge(con)
    names = _folder(tmp_path)
    monkeypatch.setattr(sm, "_opens_as", lambda *_a: True)
    monkeypatch.setattr(segment_open, "_shared_is_encrypted", lambda: None)
    assert sm.settle(con) == "left" and _folder(tmp_path) == names


def test_a_sweep_that_overwrites_old_copies_is_not_waited_for_with_the_gate(tmp_path, monkeypatch):
    con = _library(tmp_path, monkeypatch)
    monkeypatch.setattr(sm, "_SWEEP_WAIT_S", 0.05)
    with segment_open._REWRITE_SWEEP_LOCK, pytest.raises(sm.MergeRefused, match="busy"):
        _merge(con)
    with _crash_before(monkeypatch, 4), pytest.raises(_Crash):
        _merge(con)
    with segment_open._REWRITE_SWEEP_LOCK, pytest.raises(sm.MergeRefused, match="busy"):
        sm.settle(con)
    assert sm.settle(con) == "rolled_back"


def test_settling_holds_the_lease_and_looks_for_a_neighbour_again_under_it(tmp_path, monkeypatch):
    from src.database import corpus_lease

    con = _library(tmp_path, monkeypatch)
    with _crash_before(monkeypatch, 4), pytest.raises(_Crash):
        _merge(con)
    names, seen = _folder(tmp_path), []

    def neighbour(kind):
        seen.append(kind in corpus_lease.active_leases())
        return len(seen) == 2

    with monkeypatch.context() as m:
        m.setattr(corpus_lease, "held_by_a_live_neighbour", neighbour)
        assert sm.settle(con) == "left"
    assert seen == [False, True] and _folder(tmp_path) == names
    assert sm.settle(con) == "rolled_back"


def test_a_reader_that_comes_back_every_time_ends_as_busy_and_the_join_is_dropped(tmp_path, monkeypatch):
    con = _library(tmp_path, monkeypatch)
    monkeypatch.setattr(segment_open, "reading", lambda: True)
    asked = []
    with pytest.raises(sm.MergeRefused, match="busy"):
        _merge(con, quiet=lambda: asked.append(1))
    assert len(asked) == sm._SWAP_TRIES and _folder(tmp_path) == ["seg-1.db", "seg-2.db"]


def test_a_rename_windows_refuses_for_a_moment_is_tried_again(tmp_path, monkeypatch):
    from types import SimpleNamespace

    tries = []

    def rename(*_a):
        tries.append(1)
        if len(tries) < 3:
            raise PermissionError("in use")

    monkeypatch.setattr(segment_open, "_rename", rename)
    monkeypatch.setattr(segment_open, "_sync_folder", lambda *_a: None)
    monkeypatch.setattr(sm, "os", SimpleNamespace(name="nt", close=os.close))
    sm._move("a", "b", tmp_path)
    assert len(tries) == 3


def test_a_list_of_parts_made_right_after_a_join_waits_for_them(tmp_path, monkeypatch):
    from src.backup import segment_members

    reopen = segment_open.start_background_open
    con = _library(tmp_path, monkeypatch, parts=3)
    slow, real = threading.Event(), segment_open.SegmentSet._open_one

    def open_one(self, *a, **k):
        slow.wait(1.0)
        return real(self, *a, **k)

    monkeypatch.setattr(segment_open.SegmentSet, "_open_one", open_one)
    monkeypatch.setattr(segment_members, "_registry_rows", lambda _s: [
        {"seg_no": s.seg_no, "state": s.state, "file_name": s.file_name, "id_lo": s.id_lo, "id_hi": s.id_hi} for s in segments.registry(con) if s.seg_no >= 1])
    monkeypatch.setattr(segment_members, "open_intents", lambda _s: [])
    monkeypatch.setattr(segment_open, "start_background_open", reopen)
    segment_open.start_in_background(lambda: sqlite3.connect(tmp_path / "lib" / "open_omniscience.db", check_same_thread=False))
    inv = segment_members.take_inventory()
    assert [f.seg_no for f in inv.files] == [1, 2, 3] and inv.not_backed_up == []
    assert all(f.ident == segment_members._named_now(f.path) for f in inv.files)


@pytest.mark.skipif(os.name != "posix", reason="descriptor kinds of the POSIX sweep")
def test_descriptors_that_are_only_kept_are_let_go_after_every_file_is_written(tmp_path, monkeypatch):
    from src.safety import crypto_erase

    fds = {}
    for name in ("park", "keep", "whole"):
        (tmp_path / name).write_bytes(b"x" * 4096)
        fds[name] = os.open(tmp_path / name, os.O_RDWR)
    order, real = [], os.close
    scope_os(monkeypatch, crypto_erase, close=lambda fd: (order.append(fd), real(fd))[1])
    crypto_erase._rewrite_held([(fds[n], n, 4096) for n in ("park", "keep", "whole")], close=True)
    assert [f for f in order if f in fds.values()][0] == fds["whole"]


# --- fourth round of reads --------------------------------------------------------------------------------------------


def test_a_drive_that_gives_a_renamed_file_a_new_number_still_joins(tmp_path, monkeypatch):
    from dataclasses import replace

    con = _library(tmp_path, monkeypatch)
    before, real = _rows(con, None), sm.look_at

    def look_at(path):
        got = real(path)
        return replace(got, ident=(got.ident[0], got.ident[1] + 1)) if got is not None and ".old-" in str(path) else got

    monkeypatch.setattr(sm, "look_at", look_at)
    _merge(con)
    _open_all(con, None).close()
    assert [s.seg_no for s in _parts(con)] == [1] and _rows(con, None) == before


def test_the_gap_between_two_parts_of_one_search_is_not_used(tmp_path, monkeypatch):
    con = _library(tmp_path, monkeypatch)
    monkeypatch.setattr(sm, "_READ_GAP_S", 30.0)
    segment_open._reading(1)
    segment_open._reading(-1)  # one part was read; the search goes on to the next
    with pytest.raises(sm.MergeRefused, match="busy"):
        _merge(con)
    assert _folder(tmp_path) == ["seg-1.db", "seg-2.db"]


@pytest.mark.parametrize("known", [True, False])
def test_an_encrypt_right_after_a_join_leaves_no_plaintext_copy_unsaid(tmp_path, monkeypatch, known):
    from src.database import at_rest_state, encrypt_segments

    con = _library(tmp_path, monkeypatch)
    _merge(con)  # its two plaintext copies are not swept: the parts were not opened again
    olds = [n for n in _folder(tmp_path) if ".old-" in n]
    main = tmp_path / "lib" / "open_omniscience.db"
    if not known:
        at_rest_state.drop_retired(main, olds)
    seg = _parts(con)[0]
    monkeypatch.setattr(segment_open, "_shared_is_encrypted", lambda: True)  # the shared file is encrypted first
    with segment_open.exclusive_files(reopen=False):
        part = encrypt_segments._check_one(seg, _KEY, {}, False)
        got = encrypt_segments._one(part, _KEY, main)
    assert len(olds) == 2 and got["status"] == "encrypted"
    if known:
        assert _folder(tmp_path) == ["seg-1.db"] and not got.get("pending")
    else:
        assert got["pending"] and got["earlier_copy"] and sorted(olds) == [n for n in _folder(tmp_path) if ".old-" in n]
