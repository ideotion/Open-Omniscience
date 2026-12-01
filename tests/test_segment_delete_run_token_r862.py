"""R862 (docket row 409, stage 4e part 2): the per-run token.

The shared file and the at-rest record each hold a random run token, replaced together at each start and each clean close
(``segment_delete.refresh_run_token``). A pending source delete finishes without a person only when the two match, on top of
R856's (a)-(d): a copy of the shared file taken in an EARLIER run and put back in place, even over the same inode and with no
delete finished since (where (b) cannot tell), carries a token the record has replaced. That case is worded "put_back" and
waits for a person. A copy taken and put back within ONE run is accepted (R862 (1)): nothing on disk tells the two apart."""

from __future__ import annotations

import ast
import json
import os
from pathlib import Path

import pytest

from src.database import at_rest_state, segment_delete
from tests import test_segment_delete as base
from tests import test_segment_delete_evidence_r856 as r856
from tests._app_engine import app_sqlite_engine

data, shared, session, _no_writer_left = base.data, base.shared, base.session, base._no_writer_left
_counters, _rows, _seg_file, _two_segments = base._counters, base._rows, base._seg_file, base._two_segments
_main, _pending_7, _seg_rw, _evidence = r856._main, r856._pending_7, r856._seg_rw, r856._evidence

posix_only = pytest.mark.skipif(os.name != "posix", reason="inode checks (POSIX)")
_ROOT = Path(__file__).resolve().parents[1]


def _file_token(shared) -> str | None:
    row = shared.execute("SELECT value FROM derived_meta WHERE key = ?", (segment_delete.RUN_TOKEN_KEY,)).fetchone()
    return None if row is None else row[0]


def _record_tokens(data: Path) -> dict:
    path = data / at_rest_state.RECORD_NAME
    if not path.exists():
        return {}
    return json.loads(path.read_text(encoding="utf-8")).get(at_rest_state.RUN_TOKEN_FIELD, {})


def _in_place(data: Path, shared, raw: bytes) -> None:
    """Write ``raw`` over the shared file in place (``cp`` over it): the inode stays."""
    shared.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    ino = os.stat(_main(data)).st_ino
    with open(_main(data), "r+b") as f:
        f.write(raw)
        f.truncate()
    assert os.stat(_main(data)).st_ino == ino


def _fresh(data: Path):
    from sqlalchemy.orm import Session

    eng = app_sqlite_engine(_main(data))
    return eng, Session(eng)


def test_a_corpus_without_segment_files_gets_no_token_and_no_write(data, session, shared):
    before = (data / at_rest_state.RECORD_NAME).read_bytes() if (data / at_rest_state.RECORD_NAME).exists() else None
    assert segment_delete.refresh_run_token(session) is False
    assert _file_token(shared) is None
    after = (data / at_rest_state.RECORD_NAME).read_bytes() if (data / at_rest_state.RECORD_NAME).exists() else None
    assert after == before


def test_each_refresh_gives_both_one_new_token(data, session, shared):
    _two_segments(shared)
    assert segment_delete.refresh_run_token(session)
    first = _file_token(shared)
    assert _record_tokens(data) == {"cur": first}
    assert segment_delete.refresh_run_token(session)
    second = _file_token(shared)
    assert second != first and _record_tokens(data) == {"cur": second}
    assert at_rest_state.run_token_matches(_main(data), second) and not at_rest_state.run_token_matches(_main(data), first)


@posix_only
def test_a_copy_from_an_earlier_run_put_back_in_place_waits_for_a_person(data, session, shared, monkeypatch):
    """Same inode, the record's nonce entry intact, no delete finished since the copy: only the run token tells it."""
    _two_segments(shared)
    rec = _pending_7(monkeypatch, session)
    session.close()
    shared.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    earlier = _main(data).read_bytes()
    assert segment_delete.refresh_run_token(session)  # a clean close: the run the copy was taken in ends
    session.close()
    _in_place(data, shared, earlier)
    seg1, seg2 = _seg_file(data, 1).read_bytes(), _seg_file(data, 2).read_bytes()
    eng, s = _fresh(data)
    try:
        assert segment_delete.read_intent(s, 7) == rec
        assert at_rest_state.pending_delete_names(_main(data), rec["nonce"]), "(c) still holds: only (e) can tell"
        assert segment_delete.pending_deletions(s)[7].reason == "put_back"
        assert segment_delete.finish_pending(s) == {"finished": 0, "pending": 0, "other_copy": 0, "put_back": 1, "dismissed": 0}
        assert segment_delete.refresh_run_token(s) is False, "a refresh never makes a put-back file's delete look current"
        assert segment_delete.pending_deletions(s)[7].reason == "put_back"
        assert _seg_file(data, 1).read_bytes() == seg1 and _seg_file(data, 2).read_bytes() == seg2
        from src.database.source_manager import SourceManager

        assert SourceManager(session=s).delete_source(7) is True  # a person's delete finishes it
        assert segment_delete.pending_deletions(s) == {}
        assert segment_delete.refresh_run_token(s), "no open delete: the two are set in step again"
        assert at_rest_state.run_token_matches(_main(data), _file_token(shared))
    finally:
        s.close()
        eng.dispose()
    assert _counters(shared) == r856._END and _rows(data, 2, 7) == (0, 0)


@posix_only
def test_a_copy_taken_and_put_back_within_one_run_is_accepted(data, session, shared, monkeypatch):
    """R862 (1): the documented limit. No start or clean close between the copy and its return, so the tokens agree."""
    _two_segments(shared)
    _pending_7(monkeypatch, session)
    session.close()
    shared.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    same_run = _main(data).read_bytes()
    _in_place(data, shared, same_run)
    eng, s = _fresh(data)
    try:
        assert segment_delete.finish_pending(s)["finished"] == 1
    finally:
        s.close()
        eng.dispose()


def test_a_crash_between_the_two_writes_of_a_refresh_still_matches(data, session, shared, monkeypatch):
    _two_segments(shared)
    assert segment_delete.refresh_run_token(session)
    old = _file_token(shared)
    # The record noted the new token, and the process died before the file committed it: the file's old token matches.
    new = at_rest_state.begin_run_token(_main(data), old)
    assert new and _record_tokens(data) == {"cur": old, "next": new}
    assert at_rest_state.run_token_matches(_main(data), old)
    # Or it died after the file committed it and before the record made it current: the new one matches.
    shared.execute("UPDATE derived_meta SET value = ? WHERE key = ?", (new, segment_delete.RUN_TOKEN_KEY))
    assert at_rest_state.run_token_matches(_main(data), new)
    # Either way the next refresh goes ahead and heals the record.
    assert segment_delete.refresh_run_token(session)
    assert list(_record_tokens(data)) == ["cur"] and _record_tokens(data)["cur"] == _file_token(shared)


def test_a_replace_of_the_corpus_file_drops_the_token(data, session, shared, monkeypatch):
    _two_segments(shared)
    _pending_7(monkeypatch, session)
    at_rest_state.forget("corpus", _main(data))
    assert _record_tokens(data) == {}
    assert segment_delete.pending_deletions(session)[7].reason == "other_copy", "(c) failed too: not worded as put back"


def test_the_record_s_token_refuses_anything_malformed(data):
    path = data / at_rest_state.RECORD_NAME
    path.write_text(json.dumps({"version": 1, "stores": {}, "run_token": {"cur": "../x", "next": 7, "other": "ab" * 16}}),
                    encoding="utf-8")
    assert at_rest_state._run_tokens(at_rest_state._read_record_at(path)) == {}
    assert not at_rest_state.run_token_matches(_main(data), "../x")
    assert not at_rest_state.run_token_matches(_main(data), None)


def test_without_a_token_in_the_file_nothing_finishes_by_itself(data, session, shared, monkeypatch):
    _two_segments(shared)
    _pending_7(monkeypatch, session)
    shared.execute("DELETE FROM derived_meta WHERE key = ?", (segment_delete.RUN_TOKEN_KEY,))
    assert segment_delete.finish_pending(session)["finished"] == 0
    assert segment_delete.refresh_run_token(session) is False


def test_a_shared_generation_at_the_ceiling_still_makes_a_readable_intent(data, session, shared, monkeypatch):
    _two_segments(shared)
    shared.execute(
        "INSERT INTO derived_meta (key, value, updated_at) VALUES (?, ?, '2026-11-29 00:00:00')",
        (segment_delete.DELETE_GEN_KEY, str(segment_delete._GEN_MAX)),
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
    assert segment_delete.read_intent(session, 7)["g"] == segment_delete._GEN_MAX
    assert segment_delete.finish_pending(session)["finished"] == 1


def test_a_segment_stamp_above_the_ceiling_is_taken_as_damaged(data, session, shared, monkeypatch):
    _two_segments(shared)
    _pending_7(monkeypatch, session)
    con = _seg_rw(data, 2)
    con.execute("UPDATE segment_meta SET delete_generation = ?", (segment_delete._GEN_MAX + 1,))
    con.close()
    shared.execute("UPDATE derived_meta SET value = ? WHERE key = ?", (str(2**62), segment_delete.DELETE_GEN_KEY))
    assert segment_delete.finish_pending(session)["finished"] == 0


def test_the_app_refreshes_the_token_at_each_start_and_each_clean_close():
    tree = ast.parse((_ROOT / "src/api/main.py").read_text(encoding="utf-8"))
    calls: dict[str, list[str]] = {}
    for fn in ast.walk(tree):
        if isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef):
            for n in ast.walk(fn):
                if isinstance(n, ast.Call) and getattr(n.func, "id", None) == "_refresh_segment_run_token":
                    calls.setdefault(fn.name, []).append(ast.literal_eval(n.args[0]))
    assert calls.get("_run_startup_upkeep") == ["start"]
    assert "close" in calls.get("lifespan", []), calls
    src = (_ROOT / "src/api/main.py").read_text(encoding="utf-8")
    assert src.index('_refresh_segment_run_token("close")') < src.index("checkpoint_before_dispose()"), "before the write-back"


def test_a_busy_write_gate_is_not_waited_for(data, session, shared, monkeypatch):
    """Security read of part 2a: at a clean close a job past its deadline may still hold the gate; the refresh gives up."""
    import threading
    import time

    from src.database import writer

    _two_segments(shared)
    took, release = threading.Event(), threading.Event()

    def holder():
        with writer.write_lock():
            took.set()
            release.wait(10)

    t = threading.Thread(target=holder, daemon=True)
    t.start()
    assert took.wait(5)
    try:
        began = time.monotonic()
        assert segment_delete.refresh_run_token(session, wait=0.2) is False
        assert time.monotonic() - began < 5
        assert _file_token(shared) is None
    finally:
        release.set()
        t.join(5)


def test_the_record_drops_the_old_token_only_once_the_new_one_is_on_disk(data, session, shared, monkeypatch):
    """Security read 2: under WAL with synchronous=NORMAL a commit sits in the log until a checkpoint. Until the file's new
    token is in the database file, the record keeps the old one beside it, so a power loss leaves the two matching."""
    _two_segments(shared)
    assert segment_delete.refresh_run_token(session)
    a = _file_token(shared)
    monkeypatch.setattr(segment_delete, "_token_on_disk", lambda s: False)
    assert segment_delete.refresh_run_token(session)
    b = _file_token(shared)
    assert _record_tokens(data) == {"cur": a, "next": b}
    assert at_rest_state.run_token_matches(_main(data), a), "the power-loss case: the file came back with the old token"
    monkeypatch.undo()
    assert segment_delete.refresh_run_token(session)
    assert list(_record_tokens(data)) == ["cur"] and not at_rest_state.run_token_matches(_main(data), a)


def test_the_token_is_on_disk_after_a_checkpoint_of_this_corpus(data, session, shared):
    _two_segments(shared)
    assert segment_delete.refresh_run_token(session)
    assert segment_delete._token_on_disk(session) is True


def test_the_first_delete_of_a_run_without_a_token_gives_the_file_one(data, session, shared, monkeypatch):
    """Security read 2: the run that makes the first segment had no corpus identity at its start, so no token. Its first
    intent writes one in the same transaction, and an interruption later in that run still finishes by itself."""
    _two_segments(shared)
    assert _file_token(shared) is None and _record_tokens(data) == {}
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
    tok = _file_token(shared)
    assert tok and _record_tokens(data) == {"next": tok}
    assert segment_delete.pending_deletions(session)[7].reason == "unavailable"
    assert segment_delete.finish_pending(session)["finished"] == 1


def test_a_file_without_a_token_beside_a_record_with_one_is_not_given_one(data, session, shared, monkeypatch):
    _two_segments(shared)
    assert segment_delete.refresh_run_token(session)
    shared.execute("DELETE FROM derived_meta WHERE key = ?", (segment_delete.RUN_TOKEN_KEY,))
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
    assert _file_token(shared) is None
    assert segment_delete.finish_pending(session)["finished"] == 0


def test_an_unreadable_record_is_never_rewritten_by_a_refresh(data, session, shared):
    _two_segments(shared)
    path = data / at_rest_state.RECORD_NAME
    path.write_bytes(b"{not json")
    assert segment_delete.refresh_run_token(session) is False
    assert path.read_bytes() == b"{not json"


def test_the_app_never_connects_to_a_store_it_does_not_have_open(monkeypatch, tmp_path):
    """The guards of main._refresh_segment_run_token: a locked, fresh, missing or gone-drive store is never touched."""
    from src.api import main
    from src.database import connect, drive_pin
    from src.database import session as sess

    called = []
    monkeypatch.setattr(segment_delete, "refresh_run_token", lambda s, **kw: called.append(1) or True)
    db = tmp_path / "open_omniscience.db"
    db.write_bytes(b"")
    monkeypatch.setattr(sess, "DB_FILE", str(db))
    monkeypatch.setattr(drive_pin, "on_frozen_drive", lambda p: False)
    for state in ("locked", "fresh"):
        monkeypatch.setattr(connect, "locked_state", lambda p, _s=state: _s)
        main._refresh_segment_run_token("close")
    monkeypatch.setattr(connect, "locked_state", lambda p: "unlocked-plaintext")
    monkeypatch.setattr(drive_pin, "on_frozen_drive", lambda p: True)
    main._refresh_segment_run_token("close")
    monkeypatch.setattr(sess, "DB_FILE", ":memory:")
    monkeypatch.setattr(drive_pin, "on_frozen_drive", lambda p: False)
    main._refresh_segment_run_token("close")
    assert called == []
    monkeypatch.setattr(sess, "DB_FILE", str(db))
    main._refresh_segment_run_token("close")  # the control: an open store is refreshed
    assert called == [1]


def test_a_delete_meeting_a_backups_freeze_is_pending_as_files_busy_and_lets_the_gate_go(data, session, shared, monkeypatch):
    """Row 579: a source delete holds the app's write gate; a backup copying the segment files holds the freeze. The delete's
    segment step waits only GATE_HOLDER_WAIT_S, then the delete is pending ("files_busy", never the file's own failure)
    and the gate is free; it finishes once the freeze ends."""
    import threading
    import time

    from src.database import segment_open
    from src.database.writer import write_lock

    monkeypatch.setattr(segment_open, "GATE_HOLDER_WAIT_S", 0.2)
    _two_segments(shared)
    held, release = threading.Event(), threading.Event()

    def backup():
        with segment_open.frozen_files():
            held.set()
            release.wait(30)

    b = threading.Thread(target=backup, daemon=True)
    b.start()
    try:
        assert held.wait(10)
        t0 = time.monotonic()
        with pytest.raises(segment_delete.SourceDeletePending) as e:
            segment_delete.delete_source_everywhere(session, 7)
        assert e.value.reason == "files_busy"
        assert time.monotonic() - t0 < 10, "the delete gave up while the backup still held the freeze"
        got: list[bool] = []

        def other_writer():
            with write_lock(timeout=5):
                got.append(True)

        t = threading.Thread(target=other_writer, daemon=True)
        t.start()
        t.join(10)
        assert got == [True], "another thread takes the app's write gate while the backup still copies"
    finally:
        release.set()
        b.join(10)
    session.rollback()
    assert segment_delete.finish_pending(session)["finished"] == 1
