"""The restore swap must survive a file the OS will not let go of (Windows).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Field report 2026-08-23, a Windows 11 instance: importing a backup died with
``[WinError 32] ... open_omniscience.db-wal``, raised by the swap step's own
``stale.unlink()``. Nothing was wrong with the backup. ``engine.dispose()``
closes the pool's IDLE connections and leaves the CHECKED-OUT ones to close as
they are returned, so the swap can meet a handle that is on its way out -- and
on POSIX that never mattered, because unlink works on an open file. Windows
refuses, so the whole import failed on a lock that would have cleared by itself.

The three properties these guards hold, and the direction each can fail in:

* the lock is recognised by ERROR CODE, never by message text (the report
  arrived in French, so any substring match would have missed the very report
  that produced the fix) -- and an error that is NOT a lock must not be
  retried, or a read-only volume costs the operator a 20s wait per file to
  reach the same answer;
* a lock is waited out, bounded, and a lock that never clears still raises;
* the WAL is checkpointed BEFORE anything is unlinked, so an abort at any
  point leaves a complete database file -- and that checkpoint is itself
  bounded, because it takes the single-writer gate and that gate's acquire has
  no timeout.
"""

from __future__ import annotations

import errno
import threading
from pathlib import Path

import pytest

from src.backup import merge as merge_mod
from src.backup.merge import (
    _checkpoint_before_swap,
    _clear_stale_side_files,
    _file_is_locked,
    _lock_holder_note,
    _replace_live_corpus,
    classify_restore_error,
)
from tests.os_scope import scope_os
from tests.wallclock_helpers import HANG_GUARD_S, SteppedClock, call_on_thread


def _win_error(winerror: int, message: str, filename: str | None = None) -> PermissionError:
    """A PermissionError shaped like the one Windows raises.

    ``winerror`` is a real attribute of OSError on Windows and simply absent
    elsewhere, so setting it is what makes this fixture faithful on Linux CI.

    ``filename`` is the THIRD OSError argument, and it has to be passed
    explicitly: a two-argument construction leaves ``.filename`` as None, which
    is not what a real file operation raises -- the OS-raised error carries the
    path it refused, which is exactly what the field report showed.
    """
    exc = PermissionError(errno.EACCES, message, filename)
    exc.winerror = winerror  # type: ignore[attr-defined]
    return exc


# --------------------------------------------------------------------------
# _file_is_locked
# --------------------------------------------------------------------------


def test_the_french_field_report_is_recognised_by_code_not_by_message():
    """The exact shape the field reported: WinError 32, message in French."""
    message = (
        "Le processus ne peut pas acceder au fichier car ce fichier est "
        "utilise par un autre processus"
    )
    assert _file_is_locked(_win_error(32, message))
    # And it is the CODE that decided: the identical message carrying no Windows
    # error code is not recognised, so no substring of it is load-bearing.
    assert not _file_is_locked(PermissionError(errno.EACCES, message))


def test_lock_violation_is_recognised_too():
    assert _file_is_locked(_win_error(33, "lock violation"))


def test_a_non_lock_windows_error_is_not_treated_as_a_lock():
    """ERROR_ACCESS_DENIED (5) is a permissions problem, not a busy file.

    This is the case that killed an errno-based check: Windows maps BOTH 32 and
    5 onto EACCES, so anything reading errno would wait out the whole budget and
    then name the wrong remedy. Waiting cannot change a permissions answer.
    """
    denied = PermissionError(errno.EACCES, "Access is denied")
    denied.winerror = 5  # type: ignore[attr-defined]
    assert denied.errno == errno.EACCES, "the fixture must share errno with a real lock"
    assert not _file_is_locked(denied)


def test_a_missing_file_is_not_a_lock():
    assert not _file_is_locked(FileNotFoundError(errno.ENOENT, "no such file"))


def test_a_posix_permission_error_is_not_treated_as_a_lock():
    """POSIX has no lock to wait out -- unlink succeeds on an open file there.

    EACCES means the directory is not writable, which no amount of waiting will
    change, so a read-only data dir must fail at once instead of costing the
    operator the full budget per file and a misdiagnosis.
    """
    assert not _file_is_locked(PermissionError(errno.EACCES, "Permission denied"))


# --------------------------------------------------------------------------
# _clear_stale_side_files
# --------------------------------------------------------------------------


def test_both_side_files_are_removed(tmp_path):
    db = tmp_path / "corpus.db"
    db.write_bytes(b"db")
    wal = tmp_path / "corpus.db-wal"
    shm = tmp_path / "corpus.db-shm"
    wal.write_bytes(b"wal")
    shm.write_bytes(b"shm")

    _clear_stale_side_files(db, wait_s=1.0)

    assert not wal.exists() and not shm.exists()
    assert db.exists(), "the database itself is replaced by os.replace, never unlinked here"


def test_absent_side_files_are_not_an_error(tmp_path):
    """The common case after a clean checkpoint: SQLite already removed them."""
    db = tmp_path / "corpus.db"
    db.write_bytes(b"db")
    _clear_stale_side_files(db, wait_s=1.0)  # must not raise


def test_a_lock_that_clears_is_waited_out(tmp_path, monkeypatch):
    """The field's actual case: a handle on its way out.

    Two refusals then success -- the import completes instead of failing on a
    lock that was about to disappear.
    """
    db = tmp_path / "corpus.db"
    db.write_bytes(b"db")
    (tmp_path / "corpus.db-wal").write_bytes(b"wal")

    real_unlink = type(db).unlink
    refusals = {"n": 0}

    def flaky(self, missing_ok=False):
        if self.name.endswith("-wal") and refusals["n"] < 2:
            refusals["n"] += 1
            raise _win_error(32, "utilise par un autre processus")
        return real_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(type(db), "unlink", flaky)
    clock = SteppedClock()
    monkeypatch.setattr(merge_mod, "time", clock)

    _clear_stale_side_files(db, wait_s=5.0)

    assert refusals["n"] == 2, "the retry must actually have been exercised"
    assert not (tmp_path / "corpus.db-wal").exists()
    assert len(clock.slept) == 2 and sum(clock.slept) < 5.0, "it must return as soon as the lock clears, not burn the budget"


def test_a_lock_that_never_clears_still_raises(tmp_path, monkeypatch):
    """The honest half: waiting is bounded, and a permanent lock is reported.

    Never silently carrying on -- leaving a stale WAL beside the incoming
    database would have SQLite replay the old log into the new file, which is
    corruption rather than a failed import.
    """
    db = tmp_path / "corpus.db"
    db.write_bytes(b"db")
    (tmp_path / "corpus.db-wal").write_bytes(b"wal")

    def always_locked(self, missing_ok=False):
        raise _win_error(32, "utilise par un autre processus")

    monkeypatch.setattr(type(db), "unlink", always_locked)
    clock = SteppedClock()
    monkeypatch.setattr(merge_mod, "time", clock)

    with pytest.raises(PermissionError):
        _clear_stale_side_files(db, wait_s=0.5)

    # the budget is a sum of sleeps on a clock that moves only when the loop sleeps: it waited the 0.5 s it was given (and not a step beyond)
    assert 0.4 <= sum(clock.slept) <= 0.5 + 0.25, f"must give up at the budget, slept {clock.slept}"


def test_an_error_that_is_not_a_lock_is_not_retried(tmp_path, monkeypatch):
    """A read-only volume answers instantly, and the answer will not change.

    The negative-space twin of the retry: a fix that retried every OSError
    would pass every test above and cost the operator the full budget per file
    to reach an identical failure.
    """
    db = tmp_path / "corpus.db"
    db.write_bytes(b"db")
    (tmp_path / "corpus.db-wal").write_bytes(b"wal")

    def read_only(self, missing_ok=False):
        raise OSError(errno.EROFS, "Read-only file system")

    monkeypatch.setattr(type(db), "unlink", read_only)
    clock = SteppedClock()
    monkeypatch.setattr(merge_mod, "time", clock)

    with pytest.raises(OSError) as caught:
        _clear_stale_side_files(db, wait_s=30.0)

    assert caught.value.errno == errno.EROFS
    assert clock.slept == [], f"a non-lock error must raise at once, it waited {sum(clock.slept):.2f} s of the 30 s budget"


# --------------------------------------------------------------------------
# _checkpoint_before_swap
# --------------------------------------------------------------------------


def test_a_checkpoint_that_completes_reports_true(monkeypatch, tmp_path):
    import src.backup.sqlite_backup as sqlite_backup
    import src.scheduler.hygiene as hygiene

    # The live file is a path of this test's own: the answer of a checkpoint that gave none depends on the log beside the live file, and the
    # shared default location holds whatever an earlier test of the run left there (this failed in a full run and passed alone).
    monkeypatch.setattr(sqlite_backup, "live_db_path", lambda: tmp_path / "live.db")
    monkeypatch.setattr(hygiene, "checkpoint_wal", lambda force=False: {"busy": 0, "log_frames": 0, "checkpointed_frames": 0})
    assert _checkpoint_before_swap(2.0) is True


@pytest.mark.parametrize(
    ("record", "folded"),
    [
        ({"busy": 0, "log_frames": 0, "checkpointed_frames": 0}, True),  # a truncate that ran: the log is empty
        ({"busy": 0, "log_frames": -1, "checkpointed_frames": -1}, True),  # no log
        ({"busy": 1, "log_frames": 10, "checkpointed_frames": 10}, True),  # a reader kept the truncate from running; every frame is in the file
        ({"busy": 1, "log_frames": 10, "checkpointed_frames": 4}, False),  # six frames are still only in the log: unlinking it loses them
        ({"busy": 1, "log_frames": -1, "checkpointed_frames": -1}, False),  # another connection held the checkpoint lock: nothing ran
        ({"busy": 1, "log_frames": 10, "checkpointed_frames": -1}, False),
        ({"busy": None, "log_frames": None, "checkpointed_frames": None}, False),  # the row could not be read
        ({"skipped": "gate busy", "detail": "a writer holds the gate"}, False),  # the checkpoint could not take the write gate
        ({"skipped": "gate busy", "busy": 0, "log_frames": 0, "checkpointed_frames": 0}, False),  # a skip is never a fold, whatever else it carries
        ({}, False),
    ],
)
def test_the_checkpoint_before_the_swap_reports_the_answer_of_the_checkpoint_not_that_its_thread_ended(monkeypatch, tmp_path, record, folded):
    """The coordinator's check of E3 fold 3, item 8: this returned True once the checkpoint THREAD ended, whatever the checkpoint answered,
    and the swap then unlinked the log: an old library whose replace then failed lost the last saves that sat only in the log."""
    import src.backup.sqlite_backup as sqlite_backup
    import src.scheduler.hygiene as hygiene

    monkeypatch.setattr(sqlite_backup, "live_db_path", lambda: tmp_path / "live.db")
    (tmp_path / "live.db-wal").write_bytes(b"frames" * 100)  # a log that is not empty: only the answer can vouch for it
    monkeypatch.setattr(hygiene, "checkpoint_wal", lambda force=False: dict(record))
    assert _checkpoint_before_swap(2.0) is folded


def test_a_checkpoint_that_ran_nowhere_vouches_for_a_log_only_when_there_is_none_to_lose(monkeypatch, tmp_path):
    import src.backup.sqlite_backup as sqlite_backup
    import src.scheduler.hygiene as hygiene

    monkeypatch.setattr(sqlite_backup, "live_db_path", lambda: tmp_path / "live.db")
    monkeypatch.setattr(hygiene, "checkpoint_wal", lambda force=False: None)  # disabled, another kind of database, or it failed
    wal = tmp_path / "live.db-wal"
    assert _checkpoint_before_swap(2.0) is True, "no log file: nothing can be lost"
    wal.write_bytes(b"")
    assert _checkpoint_before_swap(2.0) is True, "an empty log: nothing can be lost"
    wal.write_bytes(b"frames" * 100)
    assert _checkpoint_before_swap(2.0) is False, "a log with content and no answer from a checkpoint was vouched for"


def _non_empty_live_log(monkeypatch, tmp_path):
    import src.backup.sqlite_backup as sqlite_backup

    monkeypatch.setattr(sqlite_backup, "live_db_path", lambda: tmp_path / "live.db")
    (tmp_path / "live.db-wal").write_bytes(b"frames" * 100)


@pytest.mark.parametrize(
    ("record", "env", "reason", "says", "never_says"),
    [
        # the checkpoint is switched off: nothing ran, and the refusal does not claim a writer or a reader is active
        (None, "0", "switched-off", ("may still hold", "is turned off on this computer (the OO_WAL_CHECKPOINT=0 setting)", "Remove that setting, restart the app and import again"), ("being written to or read", "completely within", "still holds", "Turn it back on")),
        # it was on and gave no answer (it failed, or the database is not SQLite)
        (None, "1", "no-answer", ("may still hold", "did not answer", "Import again"), ("being written to or read", "OO_WAL_CHECKPOINT", "still holds")),
        # it answered that frames are still only in the log, or that it could not take the gate: a reader or a writer is active
        ({"busy": 1, "log_frames": 10, "checkpointed_frames": 4}, "1", "blocked", ("being written to or read", "completely within", "Let the running job finish"), ("OO_WAL_CHECKPOINT",)),
        ({"skipped": "gate busy"}, "1", "blocked", ("being written to or read",), ("OO_WAL_CHECKPOINT",)),
    ],
)
def test_the_restore_refusal_says_what_is_true_for_the_reason_the_log_was_not_folded(monkeypatch, tmp_path, record, env, reason, says, never_says):
    """The coordinator's check of E3 fold 4, item 5: with the checkpoint switched off and a log that holds saves, the refusal said the corpus
    was «still being written to or read», which is untrue then."""
    import src.scheduler.hygiene as hygiene
    from src.backup.merge import _swap_refusal

    _non_empty_live_log(monkeypatch, tmp_path)
    monkeypatch.setenv("OO_WAL_CHECKPOINT", env)
    monkeypatch.setattr(hygiene, "checkpoint_wal", lambda force=False: None if record is None else dict(record))
    why: list[str] = []
    assert _checkpoint_before_swap(2.0, why=why) is False
    assert why == [reason], why
    text = _swap_refusal(why[0])
    assert all(phrase in text for phrase in says), text
    assert not any(phrase in text for phrase in never_says), text
    assert "nothing was written to your corpus" in text


def test_a_checkpoint_that_does_not_finish_in_time_is_a_timed_out_refusal_and_a_folded_one_gives_no_reason(monkeypatch, tmp_path):
    import src.scheduler.hygiene as hygiene
    from src.backup.merge import _swap_refusal

    _non_empty_live_log(monkeypatch, tmp_path)
    release = threading.Event()
    monkeypatch.setattr(hygiene, "checkpoint_wal", lambda force=False: release.wait(30))
    why: list[str] = []
    try:
        assert _checkpoint_before_swap(0.3, why=why) is False
    finally:
        release.set()
    assert why == ["timed-out"]
    slow = _swap_refusal(why[0])
    # the checkpoint was slow: nobody is said to be writing or reading, and the log is not said to hold saves
    assert "did not finish within" in slow and "may still hold" in slow and "nothing was written to your corpus" in slow, slow
    assert not any(phrase in slow for phrase in ("being written to or read", "completely within", "still holds", "OO_WAL_CHECKPOINT")), slow
    monkeypatch.setattr(hygiene, "checkpoint_wal", lambda force=False: {"busy": 0, "log_frames": 0, "checkpointed_frames": 0})
    why = []
    assert _checkpoint_before_swap(2.0, why=why) is True and why == []


def test_the_restore_refuses_when_the_checkpoint_did_not_fold_the_log():
    """The call site: a False answer is a refusal before anything is written, and the swap (which unlinks the log) comes after it."""
    import inspect

    from src.backup import merge

    source = inspect.getsource(merge)
    gate = source.index("if not _checkpoint_before_swap(")  # row 819: it now also takes the wait and the stop callable
    refusal = source[gate : gate + 450]  # row 1678: first, whether another program is what kept the log
    assert "raise RestoreRefused(_swap_refusal(why[0] if why else" in refusal, refusal  # the refusal names the reason the checkpoint gave
    assert gate < source.index("_carry_and_swap(working, target, report", gate)  # the carry and the replace, under the write gate


def test_a_checkpoint_blocked_behind_a_writer_is_bounded(monkeypatch):
    """The reason this is bounded at all.

    ``checkpoint_wal`` takes the single-writer gate and that gate's acquire has
    NO timeout, so calling it straight would turn an import that fails fast into
    one that hangs forever behind another writer. A checkpoint that cannot
    finish MEANS a writer is active, which is the one condition the swap must
    not run under -- so False here makes the caller abort, and the corpus is
    left exactly as it was.
    """
    import src.scheduler.hygiene as hygiene
    from src.database.writer import write_lock

    entered = threading.Event()
    finished = threading.Event()
    release = threading.Event()
    holder_in = threading.Event()

    def blocked(force=False):
        entered.set()
        with write_lock():
            pass
        finished.set()

    monkeypatch.setattr(hygiene, "checkpoint_wal", blocked)

    def holder():
        with write_lock():
            holder_in.set()
            release.wait(3 * HANG_GUARD_S)

    thread = threading.Thread(target=holder, daemon=True)
    thread.start()
    try:
        assert holder_in.wait(HANG_GUARD_S), "the fixture never took the write gate"

        # the gate is held for three guards, so a checkpoint that waited for it cannot come back inside one: coming back is the budget working
        came_back, answered = call_on_thread(_checkpoint_before_swap, 1.0)
        # Captured HERE: releasing the gate below lets the worker finish, so
        # asserting on the events afterwards would read the wrong moment.
        was_entered, was_finished = entered.is_set(), finished.is_set()
    finally:
        release.set()

    assert came_back, "the checkpoint waited for the writer instead of giving up at its budget"
    assert answered is False
    assert was_entered and not was_finished, "the checkpoint must genuinely have been stuck"
    assert finished.wait(HANG_GUARD_S), "and it drains once the gate frees -- never abandoned mid-write"


# --------------------------------------------------------------------------
# classify_restore_error
# --------------------------------------------------------------------------


def test_a_locked_file_is_explained_and_the_corpus_declared_untouched():
    detail = classify_restore_error("restore", _win_error(32, "utilise par un autre processus"))
    assert "still has your corpus open" in detail
    assert "Nothing was changed" in detail, (
        "the reassurance is the important half -- this is raised before the swap"
    )
    assert "utilise par un autre processus" in detail, "the original detail is kept, not lost"


def test_an_integrity_error_is_still_classified_as_a_data_merge_conflict():
    """Negative-space twin: the new branch must not swallow the old ones.

    It sits ABOVE the integrity branch, so a lock check that were too broad
    would relabel every constraint failure as a locked file.
    """
    import sqlite3

    detail = classify_restore_error(
        "restore", sqlite3.IntegrityError("UNIQUE constraint failed: keyword_mentions.keyword_id")
    )
    assert "data-merge issue, not a version mismatch" in detail
    assert "still has your corpus open" not in detail


# --------------------------------------------------------------------------
# the order of the swap steps
# --------------------------------------------------------------------------


def test_the_swap_checkpoints_before_it_unlinks_anything():
    """Order is load-bearing, so it is asserted from the parse tree.

    Committed transactions live in the WAL until a checkpoint moves them into
    the database file. Unlinking a NON-empty WAL and then failing to finish the
    replace would lose exactly those -- so the checkpoint has to come first, and
    then an abort at any later point is free: the database file is complete on
    its own and nothing has been written to it.

    Read through ``ast`` rather than as text: a comment explaining this ordering
    necessarily names the same calls, so a substring search would be satisfied
    by the explanation of the rule instead of the rule.
    """
    import ast
    import inspect

    from src.backup import merge as merge_mod

    tree = ast.parse(inspect.getsource(merge_mod))
    body = next(
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef) and node.name == "run_restore"
    )

    # The swap's steps moved into ONE helper shared with the repair (``swap_in_corpus``, E3): run_restore checkpoints, then calls it, and
    # the helper disposes the engine, clears the side files and replaces the file, in that order.
    helper = next(
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef) and node.name == "swap_in_corpus"
    )

    def _order(fn_node, wanted):
        seen: list[tuple[int, str]] = []
        for node in ast.walk(fn_node):
            if not isinstance(node, ast.Call):
                continue
            fn = node.func
            name = fn.id if isinstance(fn, ast.Name) else getattr(fn, "attr", None)
            if name in wanted:
                seen.append((node.lineno, name))
        found = [name for _, name in sorted(seen)]
        for name in wanted:
            assert name in found, f"{name} is not called in {fn_node.name} at all"
        return {name: found.index(name) for name in wanted}

    # run_restore reaches the helper through ``_carry_and_swap`` (the write-gate hold, 2026-10-13); the helper's own call is checked in it.
    before = _order(body, {"_checkpoint_before_swap", "_carry_and_swap"})
    assert before["_checkpoint_before_swap"] < before["_carry_and_swap"], (
        "the checkpoint needs a live engine, so it must run before the swap helper disposes it"
    )
    where = _order(helper, {"dispose_engine", "_clear_stale_side_files", "_replace_live_corpus"})
    assert where["dispose_engine"] < where["_clear_stale_side_files"], (
        "dispose first, or the pool's own idle handles are what blocks the unlink"
    )
    assert where["_clear_stale_side_files"] < where["_replace_live_corpus"], (
        "the stale WAL must be gone before the incoming database takes its place, "
        "or SQLite replays the old log into the new file"
    )


# --------------------------------------------------------------------------
# _replace_live_corpus -- the step the first cut of this fix left bare
# --------------------------------------------------------------------------
#
# Windows MoveFileEx refuses to replace a file another process still holds open,
# with the SAME ERROR_SHARING_VIOLATION the unlinks meet. Guarding only the
# unlinks moved the failure from "...db-wal" to "...db" and changed nothing else.


def test_the_replace_waits_out_a_lock_on_the_destination(tmp_path, monkeypatch):
    working = tmp_path / "working.db"
    target = tmp_path / "corpus.db"
    working.write_bytes(b"new")
    target.write_bytes(b"old")

    import src.backup.merge as merge_mod

    real_replace = merge_mod.os.replace
    refusals = {"n": 0}

    def flaky(src, dst):
        if refusals["n"] < 2:
            refusals["n"] += 1
            raise _win_error(32, "utilise par un autre processus")
        return real_replace(src, dst)

    scope_os(monkeypatch, merge_mod, replace=flaky)

    _replace_live_corpus(working, target, wait_s=5.0)

    assert refusals["n"] == 2, "the retry must actually have been exercised"
    assert target.read_bytes() == b"new", "the merged corpus must be in place"


def test_the_replace_gives_up_at_the_budget_and_leaves_both_files(tmp_path, monkeypatch):
    """A permanent refusal must still end in an answer, with nothing damaged.

    os.replace is atomic, so a refusal leaves both files exactly as they were --
    and by this point the live corpus has been checkpointed, so it is complete on
    its own even with its side files already gone.
    """
    working = tmp_path / "working.db"
    target = tmp_path / "corpus.db"
    working.write_bytes(b"new")
    target.write_bytes(b"old")

    import src.backup.merge as merge_mod

    scope_os(monkeypatch, merge_mod, replace=lambda src, dst: (_ for _ in ()).throw(_win_error(32, "utilise")))

    clock = SteppedClock()
    monkeypatch.setattr(merge_mod, "time", clock)

    with pytest.raises(PermissionError):
        _replace_live_corpus(working, target, wait_s=0.5)

    assert 0.4 <= sum(clock.slept) <= 0.5 + 0.25, f"must give up at the budget, slept {clock.slept}"
    assert target.read_bytes() == b"old", "the live corpus must be untouched"
    assert working.read_bytes() == b"new", "and the merged copy must survive too"


def test_the_replace_does_not_retry_a_non_lock_error(tmp_path, monkeypatch):
    """Negative-space twin: a cross-device refusal answers instantly and forever."""
    working = tmp_path / "working.db"
    target = tmp_path / "corpus.db"
    working.write_bytes(b"new")
    target.write_bytes(b"old")

    import src.backup.merge as merge_mod

    def cross_device(src, dst):
        raise OSError(errno.EXDEV, "Invalid cross-device link")

    scope_os(monkeypatch, merge_mod, replace=cross_device)
    clock = SteppedClock()
    monkeypatch.setattr(merge_mod, "time", clock)

    with pytest.raises(OSError) as caught:
        _replace_live_corpus(working, target, wait_s=30.0)

    assert caught.value.errno == errno.EXDEV
    assert clock.slept == [], f"a non-lock error must raise at once, it waited {sum(clock.slept):.2f} s of the 30 s budget"


def test_a_lock_retry_re_disposes_the_engine(tmp_path, monkeypatch):
    """Anything in this process that touches the database re-opens the pool.

    Then WE are the holder, waiting for ourselves -- so the retry re-disposes.
    Costs nothing when nothing reopened; it is the only thing that helps when
    something did.
    """
    import src.backup.merge as merge_mod

    disposals = {"n": 0}
    monkeypatch.setattr(
        "src.database.session.dispose_engine",
        lambda: disposals.__setitem__("n", disposals["n"] + 1),
    )

    working = tmp_path / "working.db"
    target = tmp_path / "corpus.db"
    working.write_bytes(b"new")
    target.write_bytes(b"old")
    scope_os(monkeypatch, merge_mod, replace=lambda src, dst: (_ for _ in ()).throw(_win_error(32, "utilise")))

    with pytest.raises(PermissionError):
        _replace_live_corpus(working, target, wait_s=3.0)

    assert disposals["n"] >= 1, "a lock retry must re-dispose the engine at least once"


# --------------------------------------------------------------------------
# _lock_holder_note -- which of the two opposite answers is it
# --------------------------------------------------------------------------


def test_the_note_says_when_this_app_itself_holds_the_file(tmp_path):
    """The answer that means 'closing programs will not help -- it is our bug'."""
    held = tmp_path / "corpus.db-wal"
    held.write_bytes(b"x")
    with held.open("rb"):
        note = _lock_holder_note(_win_error(32, "utilise", str(held)))
    if not note:
        pytest.skip("psutil is an optional extra and is absent")
    assert "own process still has that file open" in note
    assert "bug in the app" in note


def test_the_note_says_when_something_else_holds_it(tmp_path):
    """The answer that means 'close antivirus or the other copy of the app'."""
    not_held = tmp_path / "corpus.db-wal"
    not_held.write_bytes(b"x")
    note = _lock_holder_note(_win_error(32, "utilise", str(not_held)))
    if not note:
        pytest.skip("psutil is an optional extra and is absent")
    assert "does NOT have that file open" in note
    assert "antivirus" in note


def test_the_note_is_silent_when_it_cannot_tell(tmp_path):
    """No filename to check means no note -- never a guess.

    A diagnostic that invents an answer is worse than one that stays quiet: the
    operator would act on it.
    """
    bare = PermissionError(errno.EACCES, "no filename attached")
    bare.winerror = 32  # type: ignore[attr-defined]
    assert _lock_holder_note(bare) == ""


def test_the_note_is_silent_without_psutil(tmp_path, monkeypatch):
    """psutil is an optional extra; a core install must degrade, not crash."""
    import builtins

    real_import = builtins.__import__

    def no_psutil(name, *args, **kwargs):
        if name == "psutil":
            raise ImportError("no psutil in this install")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", no_psutil)
    held = tmp_path / "corpus.db-wal"
    held.write_bytes(b"x")
    assert _lock_holder_note(_win_error(32, "utilise", str(held))) == ""


def test_a_locked_file_message_carries_the_wait_and_the_holder_note(tmp_path):
    """The operator must learn how long we tried and who to blame."""
    from src.backup.merge import _SWAP_HANDLE_WAIT_S

    not_held = tmp_path / "corpus.db-wal"
    not_held.write_bytes(b"x")
    detail = classify_restore_error("restore", _win_error(32, "utilise", str(not_held)))

    assert f"Waited {_SWAP_HANDLE_WAIT_S:.0f}s" in detail
    assert "Nothing was changed" in detail


def test_the_swap_shares_one_wait_budget_across_all_three_steps():
    """-wal, -shm and the replace all face the same holder.

    A per-step budget would stall a doomed swap for three times as long while
    the message told the operator it had waited once -- so the deadline is
    computed once and each step gets whatever is left. Read through ``ast``, so
    the comment explaining the rule cannot satisfy the check for it.
    """
    import ast
    import inspect

    from src.backup import merge as merge_mod

    tree = ast.parse(inspect.getsource(merge_mod))
    # The three steps are in the ONE swap helper (``swap_in_corpus``, shared with the repair since E3), where the deadline is computed.
    run_restore = next(
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef) and node.name == "swap_in_corpus"
    )

    budgeted = {}
    for node in ast.walk(run_restore):
        if not isinstance(node, ast.Call):
            continue
        fn = node.func
        name = fn.id if isinstance(fn, ast.Name) else getattr(fn, "attr", None)
        if name in ("_clear_stale_side_files", "_replace_live_corpus"):
            budgeted[name] = {kw.arg for kw in node.keywords}

    assert set(budgeted) == {"_clear_stale_side_files", "_replace_live_corpus"}, (
        f"both swap steps must be called in swap_in_corpus, found {sorted(budgeted)}"
    )
    for name, kwargs in budgeted.items():
        assert "wait_s" in kwargs, (
            f"{name} must be given the REMAINING budget, or it starts a fresh one"
        )

    assigned = [
        t.id
        for node in ast.walk(run_restore)
        if isinstance(node, ast.Assign)
        for t in node.targets
        if isinstance(t, ast.Name) and t.id == "swap_deadline"
    ]
    assert len(assigned) == 1, (
        f"the swap deadline must be computed exactly once, found {len(assigned)}"
    )


def test_both_side_files_share_ONE_budget_not_one_each(tmp_path, monkeypatch) -> None:
    """A per-file budget spends twice what the caller allotted.

    -wal and -shm are held by the same process for the same reason, so giving
    each the full window makes a doomed swap wait 2x what its own message says.
    Worse, the caller computes the REPLACE's budget from what is left -- so
    over-spending here leaves the step that actually matters with nothing.

    THE SCENARIO IS THE WHOLE TEST. Locking both files permanently does NOT
    discriminate: the first one raises at its deadline and the second is never
    reached, so a per-file budget spends exactly as long as a shared one. -wal
    has to be released PARTWAY so the loop actually gets to -shm -- only then
    does a fresh window for the second file show up as time on the clock.

    Behavioural on purpose: the ast guard above asserts the call-site shape and
    passes against a per-file budget, because the sharing happens inside the
    function it never looks at.

    THE INPUT IS 2.0s, NOT 1.0s, AND THAT IS THE WHOLE CALIBRATION. The retry
    loop checks the deadline BEFORE ``time.sleep(0.25)``, so an iteration that
    starts a hair inside the budget legitimately returns one whole quantum past
    it -- the shared case is bimodal at ``budget`` or ``budget + 0.25``. The bar
    used to be 1.25 = ``budget + exactly one quantum``, i.e. it allowed the
    overshoot and left nothing for ``sleep()`` returning late, so the macOS lane
    measured 1.353s and 1.385s (both lanes, same commit -- systematic, not a
    flake) and reported a working shared budget as a per-file one. An idle Linux
    box measured 1.213-1.226 against that same 1.25: 24ms of headroom.

    Fixed by raising the INPUT rather than lowering the bar, because the noise
    here is a FIXED term (one quantum) while the signal scales with the budget,
    so a bigger budget is strictly more discriminating. Measured, sweeping the
    release across a full quantum, 10 runs each:

        budget 1.0   shared 1.001-1.218   per-file >= 1.50   bar 1.25  (0.03 slack)
        budget 2.0   shared 2.002-2.002   per-file >= 3.00   bar 2.60  (0.35 slack)

    Worst legal shared value is ``budget + 0.25`` = 2.25, so 2.6 clears the
    overshoot AND stays 0.4s below the cheapest per-file outcome.
    """
    from src.backup import merge as merge_mod

    target = tmp_path / "open_omniscience.db"
    target.write_bytes(b"corpus")
    for suffix in ("-wal", "-shm"):
        target.with_name(target.name + suffix).write_bytes(b"x")

    budget = 2.0
    clock = SteppedClock()  # the retry loop's sleeps move it, nothing else: the budget is spent in the loop's own steps
    monkeypatch.setattr(merge_mod, "time", clock)
    release_wal_at = clock.now + 1.0
    real_unlink = Path.unlink

    def _fake(self, missing_ok=False):  # noqa: ANN001
        name = str(self)
        if name.endswith("-shm"):
            raise _win_error(32, "held", name)  # never released
        if clock.now < release_wal_at:
            raise _win_error(32, "held", name)  # released halfway through
        return real_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", _fake)
    monkeypatch.setattr(merge_mod, "_SWAP_HANDLE_WAIT_S", 999.0)

    started = clock.now
    with pytest.raises(OSError):
        merge_mod._clear_stale_side_files(target, wait_s=budget)
    spent = clock.now - started

    # Shared: -wal clears at ~1.0s, -shm gets the remaining ~1.0s => ~2.0s total
    # (up to 2.25 -- see the docstring on the pre-sleep deadline check).
    # Per-file: -shm starts a FRESH 2.0s window => >= 3.0s. The bar sits between
    # them with room on both sides, so this is a factor, never a few milliseconds.
    assert spent < 2.6, (
        f"spent {spent:.2f}s of a {budget:.1f}s budget — each file started its own window"
    )
    assert spent >= budget * 0.8, (
        f"spent only {spent:.2f}s — the budget was not actually honoured, so this "
        f"test would pass for a reason unrelated to sharing"
    )
