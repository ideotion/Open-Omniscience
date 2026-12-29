"""The repair's data-version read inside the swap window, against a writer parked behind that window (the WAL thread, 27 Oct 2026).

THE QUESTION (coordinator item 2 of 20:42Z). ``repair._swap`` hands ``swap_in_corpus`` a ``check`` that runs INSIDE the swap window, before
anything changes on disk: ``_Probe.moved()``, which takes SQLite's write lock (``BEGIN IMMEDIATE``, on a connection opened with a 30 s busy
timeout, ``repair._probe_open``) to ask whether any other connection committed since the copy began. Can a writer hold that lock while it is
itself blocked behind the window the probe runs in? Then neither can move: the probe waits for the lock, the writer waits for the window (or for
the gate the repair holds across it), and the window ends when the probe gives up.

WHAT THE TESTS HOLD.

* ``test_a_thread_that_opens_a_second_connection_under_its_write_lock_makes_the_probe_wait_out_its_busy_timeout`` FORCES the first shape: a writer
  holds the lock on a connection made before the window, and asks the guarded engine for a second one after the window opened. The probe starts
  only once the writer is parked inside the wait for the window (``gen._wait``, called from ``connecting()``): the second connection is not made
  while the window is held (the creator has run once, for the first, when the probe fails), the probe fails with ``database is locked`` (the
  repair turns any failure of it into ``Declined("writer-busy")``, ``repair.py`` ``written_to_since``: the copy and its sidecar stay, nothing is
  switched), the window ends, and only then does the writer's second connection open, on the live file. The wait is the probe's busy timeout:
  30.065 s with the production 30 s (measured with the same shape on the app's own engine, 27 Oct 2026); this test gives the probe 0.5 s.
* ``test_a_thread_that_wrote_outside_the_gate_and_then_needs_the_gate_makes_the_probe_wait_out_its_busy_timeout`` FORCES the second shape, which
  needs no second connection and is invisible to a pool-checkout sweep: ``repair.run`` holds the single-writer gate across the window
  (``with write_lock():``), so a thread that wrote through a path the gate does not see and then enters ANY gated operation waits on the gate
  while it holds SQLite's lock.
* ``test_a_thread_that_touches_its_connection_again_lets_go_and_the_probe_goes_through`` is the CONTROL, the case the design counts on: the
  writer's next statement on a connection made before the window is refused as stale, the refusal invalidates the connection (the driver
  connection is closed, so SQLite's lock is free), and the probe's ``BEGIN IMMEDIATE`` goes through at once (measured 0.33 s of which 0.3 s was
  the writer's own delay). The writer does NOT roll back before the probe has answered, so the refusal's ``invalidate()`` is what frees the lock.

WHY IT IS A LIMIT AND NOT A DEFECT. A thread holds SQLite's write lock only inside a transaction that took it (a write, or a ``BEGIN
IMMEDIATE``). The gated writers (every ORM flush, ORM-issued DML and textual write, the explicit ``write_lock()`` sites, and the settings saves:
``kv_store.kv_set_json`` and ``kv_delete`` take ``write_lock()`` and then a raw ``connect()``, which never passes ``connecting()``) cannot be in
that state when the repair's window opens: the repair holds the gate for the whole repair, a gated writer's pooled connection is taken BEFORE the
gate (``writer.connection_first``), and the gate is released only at its commit or rollback, so a gate holder waited for by ``write_lock()`` has
already ended its transaction. What can
reach the probe's wait is a writer the gate does not see (a Core or raw-driver write transaction) that then (a) asks the guarded engine for a
SECOND connection, or (b) enters a gated operation. In ``src/`` the writers the gate does not see are the DDL steps of ``init_db``
(``maintenance.ensure_*``, ``migrate``, ``fts.ensure_fts``; ``source_identity`` opens ``BEGIN IMMEDIATE`` on a Core connection), which run at
launch and unlock, before the boot steps of which the repair is one, and again as ``init_db`` after a restore's swap and after a repair's own swap.
(``library_generation.py``'s module docstring also lists ``spell_index`` and the ``fts`` rebuilds; those run through ``session_scope`` text
statements and under ``write_lock()``, so they are gated, and that list is stale.) That no such step runs on another thread during a repair, and that none opens a second pooled
connection or enters the gate while it holds the lock, is read from the call sites, not proved. ``scheduler/hygiene.py`` runs a PASSIVE
checkpoint outside the gate, which takes no write lock. A sweep of the test suite for a nested open made while the first connection had written
(shape (a) only: 136,587 checkouts, 103,477 of them by a thread that already held another, 668 of those with the held connection inside a
transaction that had changed rows) found every one held by an ORM session and none by Core or raw code. The restore has no such read: its window
waits for no SQLite lock.

WHAT IT DOES NOT COVER. Windows, where the file steps wait (up to ``_SWAP_HANDLE_WAIT_S``, 300 s; ``_retry_while_locked`` retries a sharing
or lock violation, winerror 32 and 33) for every handle on the live file to close: a thread parked in ``connecting()`` with a connection checked out holds
its handle, whether or not it wrote, and a thread queued on the gate with a connection checked out does the same, for the repair's file steps
(``swap_in_corpus`` runs under the gate) as for the restore's. That is the shape ``backup.merge`` measured (``_carry_and_swap``) and the rollup
build's boundary check avoids on purpose (``rollup_serve._require_library_unchanged`` never waits for the window); it is not exercised here. The
engine of ``read_snapshot`` is a second guarded engine (``guarded_creator`` + ``attach``): a rule keyed on a connection count must cover both.

THE RULING (R660, 2026-11-13, OPEN_QUEUE item 18 / R338, R340): closed as this STATED LIMIT, with no build. ``connecting()`` does not
refuse a thread that already holds a connection: the shapes above need a writer the gate does not see, and the shipped app has none that runs
during a repair. So that a LATER such writer cannot arrive unseen, ``test_every_raw_write_lock_transaction_in_src_is_classified`` below pins
every ``BEGIN IMMEDIATE`` / ``BEGIN EXCLUSIVE`` a statement in ``src/`` issues (the transaction the gate does not see, which is what holds
SQLite's write lock outside it), file by file, each with the reason it cannot meet the repair's window. A new one fails that test until its
row says why, or until item 18's refusal on the swap path is built.

WHAT THAT GUARD DOES NOT SEE, stated so it is not read as more than it is: it matches the literal text ``BEGIN IMMEDIATE`` / ``BEGIN
EXCLUSIVE`` only. An ungated writer that takes the write lock another way (a Core ``engine.begin()`` or ``exec_driver_sql`` write, a plain
``BEGIN`` followed by a write, a raw ``sqlite3`` connection's implicit transaction) passes it, and so does a site that moves inside a file
already pinned, since it counts per file. The limit itself is unchanged by that: it rests on the shipped app having no such writer during a
repair, which this test checks only for its commonest spelling.

No test here reads a clock for its verdict: the ORDER is asserted (the creator had not run for the second connection when the probe failed and the
writer was inside the wait or queued on the gate; it had when the window was over), and the 0.5 s is the probe's own busy timeout, which the property does not
depend on.
The control's probe waits ``HANG_GUARD_S`` like every other bound in the suite: a healthy run is let through in milliseconds, and only a mutant (a refusal
that does not invalidate leaves the lock held until the probe gives up) pays it.
"""

from __future__ import annotations

import sqlite3
import threading
from pathlib import Path

import pytest
from sqlalchemy import text

from src.backup.merge import swap_in_corpus
from src.database import library_generation as gen
from src.database import repair
from src.database.writer import write_gate_waiters, write_lock
from tests._app_engine import app_sqlite_engine
from tests.wallclock_helpers import HANG_GUARD_S, wait_until

#: The probe's busy timeout in the forced cases (production: 30 s). The property is the ORDER around it, not the figure.
_PROBE_BUSY_S = 0.5
#: The control's: a probe that is let through waits only as long as the writer takes (milliseconds); this is how long its mutant takes to fail.
_CONTROL_BUSY_S = HANG_GUARD_S


def _store(path: Path) -> None:
    con = sqlite3.connect(path)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("CREATE TABLE notes (id INTEGER PRIMARY KEY, body TEXT)")
    con.execute("INSERT INTO notes (body) VALUES ('before')")
    con.commit()
    con.close()


class _World:
    """A library file, an engine over it whose connections are opened the way the app's are (through the guarded creator, with the generation
    guard attached), a stand-in for the copy the swap would put in place (never reached: the check raises or the probe goes through first), and
    the repair's data-version probe on the live file."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, busy_s: float) -> None:
        self.live = tmp_path / "live.db"
        _store(self.live)
        self.opened: list[int] = []  # one entry per connection the creator really made, in order

        def _open() -> sqlite3.Connection:
            self.opened.append(len(self.opened) + 1)
            return sqlite3.connect(str(self.live), check_same_thread=False)

        # A file URL: the pool is a QueuePool, as the app's is (``test_library_generation._engine``).
        self.engine = app_sqlite_engine(self.live, creator=gen.guarded_creator(_open))
        gen.attach(self.engine)
        self.working = tmp_path / "working.db"
        self.working.write_bytes(b"a copy the swap never reaches")
        # ``swap_in_corpus`` disposes the APP's engine inside the window; here that is this test's engine, so its idle connections are closed as
        # the app's are and a new connection must be made, through the creator, behind the window.
        monkeypatch.setattr("src.database.session.dispose_engine", self.engine.dispose)
        monkeypatch.setattr(
            repair, "_probe_open", lambda p: sqlite3.connect(str(p), check_same_thread=False, timeout=busy_s)
        )
        self.probe = repair._Probe(self.live)
        self.before = (self.live.stat().st_ino, self.live.read_bytes())

    def close(self) -> None:
        self.probe.close()
        self.engine.dispose()

    def untouched(self) -> bool:
        return (
            (self.live.stat().st_ino, self.live.read_bytes()) == self.before
            and self.working.read_bytes() == b"a copy the swap never reaches"
        )


@pytest.fixture
def forced(tmp_path, monkeypatch):
    world = _World(tmp_path, monkeypatch, _PROBE_BUSY_S)
    yield world
    world.close()


@pytest.fixture
def control(tmp_path, monkeypatch):
    world = _World(tmp_path, monkeypatch, _CONTROL_BUSY_S)
    yield world
    world.close()


def test_a_thread_that_opens_a_second_connection_under_its_write_lock_makes_the_probe_wait_out_its_busy_timeout(forced, monkeypatch):
    world = forced
    holding, window_open = threading.Event(), threading.Event()
    parked = threading.Event()  # the writer is inside the wait for the window
    answered = threading.Event()  # the writer's second open has an answer: it is parked, or (if connecting() let it through) it was opened
    seen: dict[str, object] = {}
    real_wait = gen._wait

    def _wait(*args, **kwargs):
        if threading.current_thread().name == "writer":
            parked.set()
            answered.set()
        return real_wait(*args, **kwargs)

    monkeypatch.setattr(gen, "_wait", _wait)

    def writer() -> None:
        c1 = world.engine.connect()
        c1.execute(text("INSERT INTO notes (body) VALUES ('written under the lock')"))  # pysqlite opens the transaction here
        seen["in_transaction"] = c1.connection.driver_connection.in_transaction
        holding.set()
        window_open.wait(HANG_GUARD_S)
        try:
            c2 = world.engine.connect()  # a connection made after the window opened: parks in ``connecting()`` until it ends
        except BaseException as exc:  # noqa: BLE001 - handed to the test
            seen["second"] = exc
            answered.set()
        else:
            seen["second"] = "opened"
            answered.set()
            seen["second_sees"] = [r[0] for r in c2.execute(text("SELECT body FROM notes ORDER BY id"))]
            c2.close()
        c1.rollback()  # the window has ended: the first connection is valid again and gives the lock back
        c1.invalidate()  # and its driver connection is closed here, not left to the garbage collector (it belongs to the pool the swap disposed)
        c1.close()

    thread = threading.Thread(target=writer, name="writer", daemon=True)
    thread.start()
    assert holding.wait(HANG_GUARD_S)

    def check() -> None:
        window_open.set()
        assert answered.wait(HANG_GUARD_S)
        assert parked.is_set(), "the writer must be parked behind the window when the probe runs (connecting() let it through)"
        try:
            world.probe.moved()
        except sqlite3.OperationalError as exc:
            seen["probe"] = str(exc)
            seen["creator_runs_when_the_probe_failed"] = len(world.opened)
            raise

    with pytest.raises(sqlite3.OperationalError, match="locked"):
        swap_in_corpus(world.working, world.live, check=check)
    thread.join(HANG_GUARD_S)
    assert not thread.is_alive()

    assert seen["in_transaction"] is True, "the writer must hold SQLite's write lock for this to be the case under test"
    assert "locked" in str(seen["probe"])
    # While the window was held the writer's second connection was not made: the creator had run once (the first connection) when the probe failed.
    assert seen["creator_runs_when_the_probe_failed"] == 1
    # Once the window was over it was, on the live file, and the lock holder's uncommitted row was not in it.
    assert seen["second"] == "opened"
    assert world.opened == [1, 2]
    assert seen["second_sees"] == ["before"]
    # A failed check switches nothing and gives the earlier connections their validity back.
    assert world.untouched()


def test_a_thread_that_wrote_outside_the_gate_and_then_needs_the_gate_makes_the_probe_wait_out_its_busy_timeout(forced, monkeypatch):
    monkeypatch.delenv("OO_WRITE_GATE", raising=False)  # the shape rests on the gate being on (``OO_WRITE_GATE=0`` makes ``write_lock()`` a no-op)
    world = forced
    holding, window_open, entering = threading.Event(), threading.Event(), threading.Event()
    seen: dict[str, object] = {}

    def writer() -> None:
        c1 = world.engine.connect()
        c1.execute(text("INSERT INTO notes (body) VALUES ('written under the lock')"))  # a Core write: the gate does not see it
        seen["in_transaction"] = c1.connection.driver_connection.in_transaction
        holding.set()
        window_open.wait(HANG_GUARD_S)
        entering.set()
        try:
            with write_lock():  # any gated operation: the repair holds the gate across the window, so this waits for it
                seen["got_the_gate_after_the_probe"] = "probe" in seen
        finally:
            c1.rollback()  # the window has ended, so the first connection is valid again; it gives the lock back
            c1.invalidate()
            c1.close()

    thread = threading.Thread(target=writer, name="writer", daemon=True)
    thread.start()
    assert holding.wait(HANG_GUARD_S)

    def check() -> None:
        window_open.set()
        assert entering.wait(HANG_GUARD_S)
        # the probe starts once the writer is queued on the gate (or, if the gate let it through, has finished)
        wait_until(lambda: write_gate_waiters() >= 1 or "got_the_gate_after_the_probe" in seen)
        assert write_gate_waiters() >= 1, "the writer must be queued on the gate when the probe runs (the gate let it through)"
        try:
            world.probe.moved()
        except sqlite3.OperationalError as exc:
            seen["probe"] = str(exc)
            raise

    # ``write_lock()`` is what ``repair.run`` takes around the whole repair
    with pytest.raises(sqlite3.OperationalError, match="locked"), write_lock():
        swap_in_corpus(world.working, world.live, check=check)
    thread.join(HANG_GUARD_S)
    assert not thread.is_alive()

    assert seen["in_transaction"] is True, "the writer must hold SQLite's write lock for this to be the case under test"
    assert "locked" in str(seen["probe"])
    # The writer could not take the gate until the repair let go of it, which is after the probe gave up: the lock was held that whole time.
    assert seen["got_the_gate_after_the_probe"] is True
    assert world.untouched()


def test_a_thread_that_touches_its_connection_again_lets_go_and_the_probe_goes_through(control):
    world = control
    holding, window_open, probed, released = (threading.Event() for _ in range(4))
    seen: dict[str, object] = {}

    def writer() -> None:
        c1 = world.engine.connect()
        c1.execute(text("INSERT INTO notes (body) VALUES ('written under the lock')"))
        holding.set()
        window_open.wait(HANG_GUARD_S)
        try:
            c1.execute(text("SELECT 1"))  # the next statement on a connection made before the window
        except gen.StaleLibraryError as exc:
            seen["touched"] = type(exc).__name__
        else:
            seen["touched"] = "ran"
        seen["invalidated"] = c1.invalidated
        # No rollback of its own until the probe has answered: only the refusal's invalidation (the driver connection is closed) can have freed the lock.
        probed.wait(HANG_GUARD_S)
        c1.rollback()
        c1.close()
        released.set()

    thread = threading.Thread(target=writer, name="writer", daemon=True)
    thread.start()
    assert holding.wait(HANG_GUARD_S)
    moved: list[bool] = []

    def check() -> None:
        window_open.set()
        try:
            moved.append(world.probe.moved())  # waits only for the writer's refusal
        finally:
            probed.set()
        raise repair.Declined("test-stop", "the check ends the swap here, so the file is not replaced")

    with pytest.raises(repair.Declined):
        swap_in_corpus(world.working, world.live, check=check)
    thread.join(HANG_GUARD_S)
    assert released.is_set()

    assert seen["touched"] == "StaleLibraryError"
    assert seen["invalidated"] is True
    assert moved == [False], "the writer's row was never committed, so the file did not move"
    assert world.untouched()


#: R660: every raw write-lock transaction a statement in ``src/`` opens, by file (the count of statements), each with why it cannot hold
#: SQLite's lock across the repair's window. Docstrings and comments are not counted; a string a statement uses is.
_RAW_WRITE_LOCK_SITES: dict[str, tuple[int, str]] = {
    "src/analytics/day_counts.py": (1, "install(): the trigger DDL, run by init_db's ensure_day_counts at launch, unlock and after a swap"),
    "src/backup/country_migration.py": (6, "the app-stopped alpha-3 migration: it holds the file with locking_mode=EXCLUSIVE, the app cannot run"),
    "src/backup/lane_merge.py": (2, "R729's lane merge: one transaction on a lane file (wiki.db, law.db), and R739's one per country on osm.db; never the corpus file the repair swaps"),
    "src/database/fts_top_parts.py": (1, "row 1105 A: build_part_lists' one transaction on the part being sealed, inside segment_write's write section; never the corpus file the repair swaps"),
    "src/backup/merge.py": (4, "the merge into the restore's disposable working copy, never the live file"),
    "src/backup/segment_restore.py": (2, "row 535: fold_segments' BEGIN IMMEDIATE per segment and for the leave-out, on the restore's STAGED copy of the backup's shared file in the private staging folder; never the live corpus file the repair swaps"),
    "src/backup/staged_key.py": (1, "row 432: _held_now, a zero-timeout probe that asks whether another program holds a staged backup copy in the private staging folder, rolled back at once; never the corpus file the repair swaps"),
    "src/database/connect.py": (1, "row 1021 (R1062, R1104): reencrypt_direct's BEGIN EXCLUSIVE then COMMIT, an empty transaction that only takes the store's exclusive lock (locking_mode EXCLUSIVE) at the start-time encryption, before the app serves anything; the repair cannot run then"),
    "src/database/encrypt_segments.py": (2, "row 1081: the encrypt over parts' two BEGIN IMMEDIATE on the shared file's derived_meta (write the pin, then clear it), each one short statement, inside exclusive_files and the app's write gate"),
    "src/database/encrypt_tool.py": (1, "row 1021 (R1104): _settle_library_at_start's BEGIN EXCLUSIVE then COMMIT, an empty transaction that takes the exclusive lock to fold a leftover log at the start-time encryption, before the app serves anything; the repair cannot run then"),
    "src/database/log_scrub.py": (1, "row 1579: one transaction that is always rolled back, with a busy timeout of 0; the pass boundary, the backup and the library copies run it inside write_lock(), which the repair holds for its copy and swap, and the unlock and the shutdown where they already ran a TRUNCATE checkpoint, which the repair's probe answers the same way"),
    "src/database/repair.py": (1, "the repair's own probe (_Probe.moved), the read this file tests"),
    "src/database/segment_delete.py": (3, "row 409 stage 4b: _start's (a lock only, rolled back) and _delete_in_segment's BEGIN IMMEDIATE on a SEGMENT file, never the shared corpus file the repair swaps; it runs inside write_lock() (delete_source_everywhere takes it), which the repair holds for its copy and swap, and only while SEGMENT_WRITES_ENABLED is on (require_writes). Row 409 (5): delete_sources_if_empty's per-segment BEGIN IMMEDIATE (a lock only, rolled back), likewise on SEGMENT files only, inside its own write_lock() and only through _open_for_delete (require_writes); its shared-file lock is an ORM-session write taken under that same gate after connection_first, a gated writer"),
    "src/database/segment_write.py": (3, "row 409 stage 3a/3c: SegmentWriter.transaction's, BulkLoad.transaction's and BulkLoad.seal's BEGIN IMMEDIATE on a SEGMENT file, never the shared corpus file the repair swaps; they run only while SEGMENT_WRITES_ENABLED is on, which nothing in src turns on (pinned by tests/test_segment_open.py), and stage 4 must place its callers outside the repair's window before it wires them"),
    "src/database/segments.py": (2, "row 409 stage 1: reserve_segment/_set_state on the shared file and commit_segment on a segment file, each one short transaction; nothing in the app calls them yet (pinned by tests/test_corpus_segments.py), and stage 2 must place its callers outside the repair's window before it wires them"),
    "src/database/source_identity.py": (3, "the source-identity DDL steps of init_db (launch, unlock, after a swap): named in this file's docstring"),
    "src/monitoring/merge_diag.py": (1, "a diagnostic merge into a scratch database it creates"),
}


def _raw_write_lock_sites() -> dict[str, int]:
    import ast
    import re

    root = Path(__file__).resolve().parents[1]
    found: dict[str, int] = {}
    for path in sorted((root / "src").rglob("*.py")):
        tree = ast.parse(path.read_text("utf-8"))
        docstrings = {id(n.value) for n in ast.walk(tree) if isinstance(n, ast.Expr) and isinstance(n.value, ast.Constant)}
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Constant)
                and isinstance(node.value, str)
                and id(node) not in docstrings
                and re.search(r"BEGIN\s+(IMMEDIATE|EXCLUSIVE)", node.value, re.IGNORECASE)
            ):
                rel = path.relative_to(root).as_posix()
                found[rel] = found.get(rel, 0) + 1
    return found


def test_every_raw_write_lock_transaction_in_src_is_classified() -> None:
    """R660: the limit above holds only while no ungated writer can take SQLite's write lock during a repair. A new raw ``BEGIN IMMEDIATE``
    or ``BEGIN EXCLUSIVE`` in ``src/`` is the commonest spelling of that kind of writer; it fails here until it is classified (or item 18's
    refusal is built). Other spellings pass (the module docstring names them)."""
    found = _raw_write_lock_sites()
    pinned = {path: count for path, (count, _why) in _RAW_WRITE_LOCK_SITES.items()}
    assert found == pinned, (
        "a raw write-lock transaction appeared, moved or went away: classify it in _RAW_WRITE_LOCK_SITES with why it cannot hold SQLite's "
        f"lock across the repair's window (R660; OPEN_QUEUE item 18). found={found}"
    )
