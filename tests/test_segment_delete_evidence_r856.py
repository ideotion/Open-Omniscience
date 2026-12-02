"""R856 (docket row 409, stage 4e): a pending source delete is finished without a person only when it is provably this
installation's own.

The four checks (``segment_delete`` module text): (a) the corpus identity of the shared file, the intent and every segment it
names agree; (b) the shared delete generation is not older than the intent's nor any segment's; (c) the installation's at-rest
record holds the intent's nonce, bound to this very file; (d) the shared file's (device, inode) is the one the intent names.
Each is shown to decide on its own (one miss, everything else intact), and the scenarios the ruling names are run: an older copy
of the shared file put back in place, a shared file from another corpus, a restore (every replace of the corpus file drops the
record's entries), a crash mid-finish, and segments that cannot be reached."""

from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path

import pytest

from src.database import at_rest_state, segment_delete
from src.database import segments as sg
from tests import test_segment_delete as base
from tests._app_engine import app_sqlite_engine

# The 4b file's fixtures and helpers, by name (one corpus set-up for both files).
data, shared, session, _no_writer_left = base.data, base.shared, base.session, base._no_writer_left
_counters, _rows, _seg_file, _two_segments = base._counters, base._rows, base._seg_file, base._two_segments

posix_only = pytest.mark.skipif(os.name != "posix", reason="inode checks (POSIX)")
_END = {3: (4, 2), 4: (0, 0), 5: (2, 1)}  # source 7 gone from every file, source 8 left: what a delete that never stopped leaves


def _main(data: Path) -> Path:
    return data / "open_omniscience.db"


def _pending_7(monkeypatch, session) -> dict:
    """Source 7's delete, started by this installation and stopped after segment 1 (segment 2 failed): its intent. The run
    has started (R862: the start-up upkeep gave the file and the record their run token)."""
    assert segment_delete.refresh_run_token(session)
    real = segment_delete._delete_in_segment

    def segment_2_fails(seg, con, source_id, g=0):
        if seg.seg_no == 2:
            raise OSError("the disk went away")
        return real(seg, con, source_id, g)

    monkeypatch.setattr(segment_delete, "_delete_in_segment", segment_2_fails)
    with pytest.raises(segment_delete.SourceDeletePending):
        segment_delete.delete_source_everywhere(session, 7)
    monkeypatch.setattr(segment_delete, "_delete_in_segment", real)
    session.rollback()
    rec = segment_delete.read_intent(session, 7)
    assert rec and rec["v"] == 2 and rec["g"] == 1
    return rec


def _seg_rw(data: Path, n: int) -> sqlite3.Connection:
    return sqlite3.connect(_seg_file(data, n), isolation_level=None)


def _evidence(data: Path, n: int) -> tuple[str | None, int] | None:
    con = sqlite3.connect(f"file:{_seg_file(data, n)}?mode=ro", uri=True)
    try:
        return sg.segment_delete_evidence(con)
    finally:
        con.close()


def _set_intent(shared, rec: dict) -> None:
    shared.execute("UPDATE derived_meta SET value = ? WHERE key = ?", (json.dumps(rec), segment_delete.INTENT_PREFIX + "7"))


def test_every_segment_carries_the_shared_file_s_corpus_identity(data, session, shared):
    _two_segments(shared)
    cid = sg.corpus_identity(shared)
    assert sg.is_corpus_id(cid)
    assert _evidence(data, 1) == (cid, 0) and _evidence(data, 2) == (cid, 0)


def test_this_installation_s_own_interrupted_delete_finishes_by_itself(data, session, shared, monkeypatch):
    _two_segments(shared)
    rec = _pending_7(monkeypatch, session)
    assert at_rest_state.pending_delete_nonces(_main(data)) == {rec["nonce"]}
    assert segment_delete.pending_deletions(session)[7].reason == "unavailable"
    assert segment_delete.finish_pending(session) == {"finished": 1, "pending": 0, "other_copy": 0, "put_back": 0, "dismissed": 0}
    assert _counters(shared) == _END and _rows(data, 2, 7) == (0, 0)
    assert at_rest_state.pending_delete_nonces(_main(data)) == frozenset(), "a finished delete leaves no entry"
    # The rerun used the intent's own generation: nothing was raised a second time.
    assert _evidence(data, 1)[1] == 1 and _evidence(data, 2)[1] == 1
    assert shared.execute("SELECT value FROM derived_meta WHERE key = ?", (segment_delete.DELETE_GEN_KEY,)).fetchone()[0] == "1"


def _miss(kind: str, data: Path, shared, rec: dict) -> None:
    other = "0" * 31 + "1"
    if kind == "a: the shared file's corpus identity":
        shared.execute("UPDATE derived_meta SET value = ? WHERE key = ?", (other, sg.CORPUS_ID_KEY))
    elif kind == "a: a segment's corpus identity":
        con = _seg_rw(data, 2)
        con.execute("UPDATE segment_meta SET corpus_id = ?", (other,))
        con.close()
    elif kind == "a: a segment with no corpus identity":
        con = _seg_rw(data, 2)
        con.execute("UPDATE segment_meta SET corpus_id = NULL")
        con.close()
    elif kind == "b: a segment newer than the shared file":
        con = _seg_rw(data, 2)
        con.execute("UPDATE segment_meta SET delete_generation = 2")
        con.close()
    elif kind == "b: a shared generation older than the intent":
        shared.execute("UPDATE derived_meta SET value = '0' WHERE key = ?", (segment_delete.DELETE_GEN_KEY,))
    elif kind == "b: a damaged shared generation":
        shared.execute("UPDATE derived_meta SET value = 'x' WHERE key = ?", (segment_delete.DELETE_GEN_KEY,))
    elif kind == "c: no entry in the record":
        at_rest_state.drop_pending_delete(_main(data), rec["nonce"])
    elif kind == "c: an entry for another file":
        path = data / at_rest_state.RECORD_NAME
        doc = json.loads(path.read_text(encoding="utf-8"))
        doc[at_rest_state.PENDING_FIELD][rec["nonce"]]["ino"] += 1
        path.write_text(json.dumps(doc), encoding="utf-8")
    elif kind == "c: an entry whose MAC does not match":
        path = data / at_rest_state.RECORD_NAME
        doc = json.loads(path.read_text(encoding="utf-8"))
        doc[at_rest_state.PENDING_FIELD][rec["nonce"]]["mac"] = "0" * 64
        path.write_text(json.dumps(doc), encoding="utf-8")
    elif kind == "c: a damaged nonce":
        _set_intent(shared, {**rec, "nonce": "../../etc"})
    elif kind == "d: another file's (device, inode)":
        _set_intent(shared, {**rec, "file": [rec["file"][0], rec["file"][1] + 1]})
    elif kind == "an intent of another version":
        _set_intent(shared, {**rec, "v": 1})
    else:  # pragma: no cover
        raise AssertionError(kind)


@posix_only
@pytest.mark.parametrize(
    "kind",
    [
        "a: the shared file's corpus identity",
        "a: a segment's corpus identity",
        "a: a segment with no corpus identity",
        "b: a segment newer than the shared file",
        "b: a shared generation older than the intent",
        "b: a damaged shared generation",
        "c: no entry in the record",
        "c: an entry for another file",
        "c: an entry whose MAC does not match",
        "c: a damaged nonce",
        "d: another file's (device, inode)",
        "an intent of another version",
    ],
)
def test_one_miss_and_the_delete_waits_for_a_person(data, session, shared, monkeypatch, kind):
    _two_segments(shared)
    rec = _pending_7(monkeypatch, session)
    _miss(kind, data, shared, rec)
    seg2 = _seg_file(data, 2).read_bytes()
    before = _counters(shared)
    out = segment_delete.finish_pending(session)
    assert out["finished"] == 0, kind
    assert _seg_file(data, 2).read_bytes() == seg2 and _rows(data, 2, 7) == (2, 2), "nothing was deleted"
    assert _counters(shared) == before and shared.execute("SELECT COUNT(*) FROM sources WHERE id = 7").fetchone()[0] == 1
    assert 7 in segment_delete.pending_deletions(session), "the source still shows a deletion pending"
    with pytest.raises(segment_delete.SourceDeletePending):
        segment_delete.delete_source_everywhere(session, 7)  # nor by any other call without a person
    session.rollback()


@posix_only
def test_a_person_s_delete_finishes_one_that_is_not_provably_ours(data, session, shared, monkeypatch):
    _two_segments(shared)
    rec = _pending_7(monkeypatch, session)
    at_rest_state.drop_pending_delete(_main(data), rec["nonce"])
    from src.database.source_manager import SourceManager

    assert SourceManager(session=session).delete_source(7) is True
    assert _counters(shared) == _END and _rows(data, 2, 7) == (0, 0)


@posix_only
def test_an_older_copy_of_the_shared_file_put_back_in_place_is_not_finished(data, session, shared, monkeypatch):
    """The copy is this corpus's own and keeps the inode (written back in place), and the record still names its intent (as
    if the entry's removal had failed): only the generation (b) tells it from the file it replaced."""
    _two_segments(shared)
    rec = _pending_7(monkeypatch, session)
    session.close()
    shared.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    older = _main(data).read_bytes()
    from sqlalchemy.orm import Session

    from src.database.source_manager import SourceManager

    eng = app_sqlite_engine(_main(data))
    s = Session(eng)
    try:
        assert segment_delete.finish_pending(s) == {"finished": 1, "pending": 0, "other_copy": 0, "put_back": 0, "dismissed": 0}
        assert SourceManager(session=s).delete_source(8) is True  # a later delete stamps generation 2 in both segments
    finally:
        s.close()
        eng.dispose()
    assert _evidence(data, 1)[1] == 2 and _evidence(data, 2)[1] == 2
    ino = os.stat(_main(data)).st_ino
    shared.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    with open(_main(data), "r+b") as f:  # cp over the file, in place
        f.write(older)
        f.truncate()
    assert os.stat(_main(data)).st_ino == ino
    assert at_rest_state.note_pending_delete(_main(data), rec["nonce"])
    seg1, seg2 = _seg_file(data, 1).read_bytes(), _seg_file(data, 2).read_bytes()
    eng = app_sqlite_engine(_main(data))
    s = Session(eng)
    try:
        assert segment_delete.read_intent(s, 7) == rec, "the older copy carries the old intent"
        assert segment_delete.finish_pending(s)["finished"] == 0
    finally:
        s.close()
        eng.dispose()
    assert _seg_file(data, 1).read_bytes() == seg1 and _seg_file(data, 2).read_bytes() == seg2


@posix_only
def test_a_shared_file_from_another_corpus_is_not_finished(data, session, shared, monkeypatch):
    """Another corpus's shared file, with its own pending delete, at this file's place: its corpus identity and nonce are its
    own, so neither the segments here nor this installation's record recognise it."""
    _two_segments(shared)
    rec = _pending_7(monkeypatch, session)
    foreign = "ab" * 16
    shared.execute("UPDATE derived_meta SET value = ? WHERE key = ?", (foreign, sg.CORPUS_ID_KEY))
    _set_intent(shared, {**rec, "corpus": foreign, "nonce": "cd" * 16})
    assert segment_delete.pending_deletions(session)[7].reason == "other_copy"
    seg2 = _seg_file(data, 2).read_bytes()
    assert segment_delete.finish_pending(session) == {"finished": 0, "pending": 0, "other_copy": 1, "put_back": 0, "dismissed": 0}
    assert _seg_file(data, 2).read_bytes() == seg2


@posix_only
def test_after_a_restore_an_open_intent_is_never_finished_without_a_person(data, session, shared, monkeypatch):
    """Every replace of the corpus file calls ``at_rest_state.forget("corpus", ...)`` (R828 (4); the merge restore's swap does,
    ``backup.merge``): that drops the record's entries, so the intent can never match again, whatever else does."""
    _two_segments(shared)
    rec = _pending_7(monkeypatch, session)
    at_rest_state.forget("corpus", _main(data))
    assert at_rest_state.pending_delete_nonces(_main(data)) == frozenset()
    assert segment_delete.pending_deletions(session)[7].reason == "other_copy"
    assert segment_delete.finish_pending(session)["finished"] == 0
    assert not at_rest_state.pending_delete_names(_main(data), rec["nonce"])


def test_a_plaintext_open_of_the_corpus_keeps_the_pending_entries(data, session, shared, monkeypatch):
    """The record's entry for a plaintext store is dropped on its every plaintext open (R828 (4)): the pending deletes are not."""
    _two_segments(shared)
    rec = _pending_7(monkeypatch, session)
    at_rest_state._write_identity("corpus", data / at_rest_state.RECORD_NAME, None)
    assert at_rest_state.pending_delete_nonces(_main(data)) == {rec["nonce"]}


def test_a_crash_mid_finish_resumes_exactly_and_leaves_one_generation(data, session, shared, monkeypatch):
    """The finish stops after every segment committed and before the shared transaction; the rerun deletes nothing more,
    moves the counters once and raises no generation again."""
    _two_segments(shared)
    _pending_7(monkeypatch, session)
    real = segment_delete._finish_in_shared
    monkeypatch.setattr(segment_delete, "_finish_in_shared", lambda *a: (_ for _ in ()).throw(OSError("the run stopped")))
    # #2551: a failure on one source no longer stops ``finish_pending``; that delete counts as still pending
    assert segment_delete.finish_pending(session)["pending"] == 1
    session.rollback()
    assert _rows(data, 2, 7) == (0, 0) and segment_delete.read_intent(session, 7) is not None
    monkeypatch.setattr(segment_delete, "_finish_in_shared", real)
    assert segment_delete.finish_pending(session) == {"finished": 1, "pending": 0, "other_copy": 0, "put_back": 0, "dismissed": 0}
    assert _counters(shared) == _END
    assert _evidence(data, 1)[1] == 1 and _evidence(data, 2)[1] == 1


def test_segments_that_cannot_be_reached_keep_the_intent_and_are_counted(data, session, shared, monkeypatch):
    _two_segments(shared)
    _pending_7(monkeypatch, session)
    os.replace(_seg_file(data, 1), data / "away-1.db")
    os.replace(_seg_file(data, 2), data / "away-2.db")
    assert segment_delete.finish_pending(session) == {"finished": 0, "pending": 1, "other_copy": 0, "put_back": 0, "dismissed": 0}
    p = segment_delete.pending_deletions(session)[7]
    assert (p.reason, p.seg_no, p.not_reached) == ("unavailable", 1, 2), "two segments not reached"
    os.replace(data / "away-1.db", _seg_file(data, 1))
    os.replace(data / "away-2.db", _seg_file(data, 2))
    assert segment_delete.finish_pending(session) == {"finished": 1, "pending": 0, "other_copy": 0, "put_back": 0, "dismissed": 0}
    assert _counters(shared) == _END


def test_the_record_s_pending_entries_refuse_anything_malformed(data):
    main = _main(data)
    main.write_bytes(b"SQLite format 3\x00" + b"\x00" * 100)
    assert not at_rest_state.note_pending_delete(main, "not-a-nonce")
    assert at_rest_state.note_pending_delete(main, "ef" * 16)
    path = data / at_rest_state.RECORD_NAME
    doc = json.loads(path.read_text(encoding="utf-8"))
    doc[at_rest_state.PENDING_FIELD]["../x"] = {"dev": 1, "ino": 2, "mac": "0" * 64}
    doc[at_rest_state.PENDING_FIELD]["12" * 16] = {"dev": "1", "ino": 2, "mac": "0" * 64}
    path.write_text(json.dumps(doc), encoding="utf-8")
    assert at_rest_state.pending_delete_nonces(main) == {"ef" * 16}
    assert not at_rest_state.pending_delete_names(main, None)
    assert at_rest_state.pending_delete_names(main, "ef" * 16)
    at_rest_state.drop_pending_delete(main, "ef" * 16)
    assert at_rest_state.pending_delete_nonces(main) == frozenset()
    assert "segment" not in path.read_text(encoding="utf-8"), "the record holds ids and MACs only"


def test_a_damaged_segment_value_waits_for_a_person_and_breaks_nothing(data, session, shared, monkeypatch):
    """Text kept by the column's affinity in ``delete_generation`` is no evidence: no error reaches the caller, every connection
    is closed, and the delete waits."""
    _two_segments(shared)
    _pending_7(monkeypatch, session)
    con = _seg_rw(data, 2)
    con.execute("UPDATE segment_meta SET delete_generation = 'x'")
    con.close()
    assert _evidence(data, 2) is None
    assert segment_delete.finish_pending(session)["finished"] == 0
    assert _rows(data, 2, 7) == (2, 2)
    os.replace(_seg_file(data, 2), data / "moved.db")  # no connection is left open on it (an open one would keep it busy on Windows)
    os.replace(data / "moved.db", _seg_file(data, 2))


@posix_only
def test_an_adopted_intent_never_stamps_a_segment_above_the_shared_generation(data, session, shared, monkeypatch):
    """A person finishes an intent from elsewhere carrying a huge generation: the segments are stamped no higher than the
    shared file, so this installation's own later deletes still finish by themselves."""
    _two_segments(shared)
    rec = _pending_7(monkeypatch, session)
    _set_intent(shared, {**rec, "g": 10**12, "nonce": "cd" * 16})
    from src.database.source_manager import SourceManager

    assert SourceManager(session=session).delete_source(7) is True
    shared_g = int(shared.execute("SELECT value FROM derived_meta WHERE key = ?", (segment_delete.DELETE_GEN_KEY,)).fetchone()[0])
    assert _evidence(data, 1)[1] <= shared_g and _evidence(data, 2)[1] <= shared_g
    real = segment_delete._delete_in_segment

    def segment_2_fails(seg, con, source_id, g=0):
        if seg.seg_no == 2:
            raise OSError("the disk went away")
        return real(seg, con, source_id, g)

    monkeypatch.setattr(segment_delete, "_delete_in_segment", segment_2_fails)
    with pytest.raises(segment_delete.SourceDeletePending):
        segment_delete.delete_source_everywhere(session, 8)
    monkeypatch.setattr(segment_delete, "_delete_in_segment", real)
    session.rollback()
    assert segment_delete.finish_pending(session) == {"finished": 1, "pending": 0, "other_copy": 0, "put_back": 0, "dismissed": 0}


def test_a_damaged_shared_generation_is_overtaken_by_the_next_intent(data, session, shared, monkeypatch):
    _two_segments(shared)
    con = _seg_rw(data, 1)
    con.execute("UPDATE segment_meta SET delete_generation = 5")
    con.close()
    shared.execute(
        "INSERT INTO derived_meta (key, value, updated_at) VALUES (?, 'x', '2026-11-29 00:00:00')", (segment_delete.DELETE_GEN_KEY,)
    )
    assert segment_delete.refresh_run_token(session)
    real = segment_delete._delete_in_segment

    def segment_2_fails(seg, con, source_id, g=0):
        if seg.seg_no == 2:
            raise OSError("the disk went away")
        return real(seg, con, source_id, g)

    monkeypatch.setattr(segment_delete, "_delete_in_segment", segment_2_fails)
    with pytest.raises(segment_delete.SourceDeletePending):
        segment_delete.delete_source_everywhere(session, 7)
    monkeypatch.setattr(segment_delete, "_delete_in_segment", real)
    session.rollback()
    assert segment_delete.read_intent(session, 7)["g"] == 6
    assert segment_delete.finish_pending(session) == {"finished": 1, "pending": 0, "other_copy": 0, "put_back": 0, "dismissed": 0}


def test_an_intent_naming_a_segment_no_longer_registered_is_left_for_a_person(data, session, shared, monkeypatch):
    _two_segments(shared)
    rec = _pending_7(monkeypatch, session)
    _set_intent(shared, {**rec, "segments": [1, 2, 9]})
    assert segment_delete.pending_deletions(session)[7].reason == "other_copy"
    assert segment_delete.finish_pending(session)["finished"] == 0
    _set_intent(shared, {**rec, "segments": []})
    assert segment_delete.pending_deletions(session)[7].reason == "other_copy"


def test_the_record_never_grows_past_what_it_can_read(data):
    main = _main(data)
    main.write_bytes(b"SQLite format 3\x00" + b"\x00" * 100)
    noted = [at_rest_state.note_pending_delete(main, f"{i:032x}") for i in range(at_rest_state._PENDING_MAX + 1)]
    assert all(noted[:-1]) and noted[-1] is False
    assert len((data / at_rest_state.RECORD_NAME).read_bytes()) <= at_rest_state.RECORD_MAX_BYTES
    assert len(at_rest_state.pending_delete_nonces(main)) == at_rest_state._PENDING_MAX
