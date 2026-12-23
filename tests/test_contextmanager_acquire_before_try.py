"""A ``@contextmanager`` must not take anything between its first statement and the ``try`` that gives it back (R161 / R163).

``library_generation.swap_window`` took the exclusive lock, read the earlier validity and reset a flag BEFORE its ``try``; an interrupt
delivered between "the holder was set" and "the ``try`` began" left the window held for ever (``scripts/signal_leak_probe.py
gate_swap_window``: 7,013 of 30,872 interrupts, before the fix). The same shape exists in any context manager that does work before its
``try``, so this scan lists every ``@contextmanager`` in ``src/`` whose statements before the first ``yield`` hold a ``with`` block, an
assignment to a subscript or attribute, or a call that is not a known pure query. Each one is named below with the reason it is allowed;
a new one fails until it is read. The reasons are checked in the other direction too: an entry whose function no longer has such a
statement fails, so the list cannot grow stale (the ratchet of ``tests/test_gates_survive_an_interrupt.py``'s allowlists).

Scope, stated: this is a scan of the SOURCE SHAPE, not a measurement. It does not decide whether a function runs on the main thread (only the
main thread receives a KeyboardInterrupt; see ``tests/test_event_loop_signal_exemption.py`` for why the server's event loop does not); R163 counts a CLI
entry as main-thread, and the name-based call graph reaches a script ``main`` from nearly every helper, so each entry below is argued by what
the gap would leak and not by who calls it.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"

# Calls that read or build a value and leave nothing behind that a ``finally`` has to give back.
_PURE_CALLS = frozenset(
    {
        "monotonic", "perf_counter", "time", "get_ident", "getattr", "str", "int", "float", "max", "min", "len", "Path", "resolve",
        "tuple", "frozenset", "list", "dict", "set", "isinstance", "object", "Event", "next", "bool", "repr", "strip", "join", "hasattr",
        "get", "unparse",
        # queries of a lock or window this module owns: they say what is held, they do not hold anything
        "held_here", "shared_held_here", "exclusive_window_open",
    }
)

_THREAD_LOCAL = "the value lives in this thread's own context (thread-local or ContextVar): a leak stays in the interrupted thread, whose Ctrl-C ends it"
_SESSION = "the object made in the gap is a SQLAlchemy Session nobody can reach; the pool takes its connection back when it is collected"
_DURABLE = "durable by design: what the gap leaves is the record that makes the boot heal finish the job"

# (path under src/, function) -> why a statement before the try is allowed to stay. Every entry was read, not pattern-matched.
_ALLOWED: dict[tuple[str, str], str] = {
    ("database/segment_open.py", "exclusive_files"): "row 1084: wait_started only WAITS for the parts' start to end; it takes nothing, so an interrupt there leaves nothing to give back",
    ("analytics/bulk_build.py", "bulk_index_window"): _DURABLE + ": open_state writes the marker BEFORE the indexes are dropped, so a gap leaves a marker and no drop",
    ("ingest/loopback_scope.py", "loopback_only"): (
        "base = _depth() only READS this thread's depth (a getattr on a thread-local); the take is inside the try and the finally "
        "sets the depth back to that value, so it is idempotent (R767)"
    ),
    ("database/segment_search.py", "bound"): (
        "seg_set.helper(...) only READS or fills a per-connection engine cache; nothing is taken that needs giving back (the engine "
        "lives with the borrowed connection and is dropped when it closes), and the connect is the with statement's own"
    ),
    ("database/segment_write.py", "transaction"): (
        "the only statement before the lock's with-block READS which thread is inside a transaction and raises before anything "
        "is taken (R826 stage 3a: a nested call refuses instead of hanging); the lock is a with-block and the owner mark is set "
        "and cleared inside its try/finally"
    ),
    ("safety/file_lock.py", "file_lock"): (
        "refuse_if_erased(path) only READS the erase latch (R802) and raises before anything is taken; there is nothing to give back"
    ),
    ("api/main.py", "lifespan"): "the lifespan runs on the event loop, which uvicorn's signal capture covers (tests/test_event_loop_signal_exemption.py); its pre-yield work is the boot",
    ("backup/merge.py", "_fts_insert_suspended"): "works on a disposable working copy (its docstring), and a DROP TRIGGER that an interrupt strands is undone by the copy's rollback or its discard",
    ("backup/merge.py", "_step_watch"): "two nested function definitions: a def takes nothing",
    ("backup/merge.py", "_quick_check_alongside"): (
        "a Lock and a Thread object are made and two functions defined, none of which takes anything; the thread is started "
        "inside the try, whose finally stops and joins it (R827 R3(a))"
    ),
    ("backup/restore_marker.py", "restoring"): (
        "the take is one counter increment under its lock, finished before the try (R712); only an asynchronous exception in the "
        "instant between leaving the lock and entering the try could leave the count raised, which refuses exports until a "
        "restart (fails closed: no restore overlaps an export), and every holder in the server process runs on a worker or request thread, which no "
        "signal interrupts"
    ),
    ("backup/runlog.py", "run"): "begin() writes a run row; an unfinished row is what the run journal reads as 'did not end', which is the truth after an interrupt",
    ("backup/runlog.py", "stage"): "a journal milestone line; an unfinished stage is what the journal shows after an interrupt",
    ("backup/timing.py", "stage"): "emits a 'begin' event to a callback; nothing is held",
    ("backup/timing.py", "sub"): "emits a 'begin' event to a callback; nothing is held",
    ("briefing/registry.py", "_wal_guard"): "drains a list of pending items in the session the caller owns; the session's own scope releases it",
    ("config/kv_store.py", "_write_slot"): "an environment read then the slot token; the slot is taken inside the try (tests/test_kv_store_write_hold.py)",
    ("database/connect.py", "held_direct_export"): (
        "row 1224: the three statements before the with-blocks only CHECK (the driver is present, the key guard is engaged, "
        "the key encodes) and raise before anything is taken; refusing() and the connection are with-blocks, and the held "
        "connection is closed by the try's finally"
    ),
    ("database/connect.py", "_interrupt_when"): "starts a daemon watcher thread that ends with the process; the Event it waits on is local and set by the finally",
    ("database/maintenance.py", "statement_deadline"): "reads a setting; the progress handler is installed after the memory check and removed in a finally",
    ("database/pool_reserve.py", "collector_role"): _THREAD_LOCAL,
    ("database/read_snapshot.py", "read_snapshot_session"): _SESSION,
    ("database/session.py", "session_scope"): _SESSION,
    ("ingest/ssrf_guard.py", "connect_scope"): _THREAD_LOCAL + " (the scope stack is per thread)",
    ("monitoring/tasks.py", "track"): "a task row the snapshot ages out (its docstring); no lock or count outlives it",
    ("reporting/evidence.py", "restored_marker_lock"): (
        _THREAD_LOCAL + " (row 370): before the yield it only computes the keys folder and its realpath and makes sure this "
        "thread's held-set exists; both locks are taken by with-blocks that give them back themselves, and the set entry is added "
        "inside the file lock's with and removed in a finally"
    ),
    ("testing/scale_bench.py", "sample_peak_rss"): "a bench helper; its sampler is a daemon thread",
    ("versioned/store.py", "lane_session"): _SESSION,
    ("wiki/service.py", "wiki_lane_session"): "create_lane is idempotent and takes nothing a gap could leave",
    ("wiki/service.py", "walk_lane_session"): "a once-per-process schema flag set after the lane exists; a gap repeats the schema check",
}


def _is_cm(fn: ast.AST) -> bool:
    return isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)) and any(
        ast.unparse(d).split(".")[-1] in ("contextmanager", "asynccontextmanager") for d in fn.decorator_list
    )


def _has_yield(node: ast.AST) -> bool:
    return any(isinstance(x, (ast.Yield, ast.YieldFrom)) for x in ast.walk(node))


def _call_name(call: ast.Call) -> str:
    f = call.func
    return f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", "?")


def _takes(stmt: ast.stmt) -> bool:
    if isinstance(stmt, (ast.With, ast.AsyncWith)):
        return True
    for x in ast.walk(stmt):
        if isinstance(x, ast.Call) and _call_name(x) not in _PURE_CALLS:
            return True
        if isinstance(x, (ast.Assign, ast.AugAssign)):
            targets = x.targets if isinstance(x, ast.Assign) else [x.target]
            if any(isinstance(t, (ast.Subscript, ast.Attribute)) for t in targets):
                return True
    return False


def pre_yield_takers(source: str) -> dict[str, list[str]]:
    """``function name -> the statements before its first yield that take something``, for every context manager in ``source``."""
    found: dict[str, list[str]] = {}
    for fn in ast.walk(ast.parse(source)):
        if not _is_cm(fn):
            continue
        first = next((k for k, st in enumerate(fn.body) if _has_yield(st)), None)  # type: ignore[attr-defined]
        if first is None:
            continue
        pre = [st for st in fn.body[:first] if not (isinstance(st, ast.Expr) and isinstance(st.value, ast.Constant))]  # type: ignore[attr-defined]
        taking = [ast.unparse(st).splitlines()[0][:70] for st in pre if _takes(st)]
        if taking:
            found[fn.name] = taking  # type: ignore[attr-defined]
    return found


def _scan() -> dict[tuple[str, str], list[str]]:
    out: dict[tuple[str, str], list[str]] = {}
    for path in sorted(_SRC.rglob("*.py")):
        rel = path.relative_to(_SRC).as_posix()
        hits = pre_yield_takers(path.read_text(encoding="utf-8"))  # a file this interpreter cannot parse fails the test: the scan must not skip it
        out.update({(rel, name): stmts for name, stmts in hits.items()})
    return out


def test_every_context_manager_that_takes_something_before_its_try_is_named():
    found = _scan()
    new = sorted(set(found) - set(_ALLOWED))
    assert not new, (
        "a @contextmanager takes something before its yield (an interrupt in that gap skips its give-back); read it, then either move the take "
        "inside the try (R161 shape: release by asking the lock, or an idempotent finally) or name it in _ALLOWED with the reason:\n"
        + "\n".join(f"  {p}::{n}: {found[(p, n)]}" for p, n in new)
    )


def test_every_allowed_entry_still_has_a_statement_to_allow():
    found = _scan()
    stale = sorted(set(_ALLOWED) - set(found))
    assert not stale, f"allowed, but no statement before the yield takes anything any more (delete the entry): {stale}"


@pytest.mark.parametrize("key", sorted(_ALLOWED))
def test_each_allowed_entry_states_its_reason(key):
    assert len(_ALLOWED[key]) > 20, f"{key}: a reason, not a label"


# --- the scan itself, on shapes -------------------------------------------------------------------------------------------


_SHAPES = '''
from contextlib import contextmanager

@contextmanager
def takes_before_try():
    _LOCK.exclusive(5)
    try:
        yield
    finally:
        _LOCK.release()

@contextmanager
def takes_inside_try():
    try:
        _LOCK.exclusive(5)
        yield
    finally:
        _LOCK.release()

@contextmanager
def queries_only():
    before = _LOCK.held_here()
    t0 = time.monotonic()
    try:
        yield
    finally:
        pass

@contextmanager
def sets_a_global_before_try():
    _STATE.flag = True
    try:
        yield
    finally:
        _STATE.flag = False

@contextmanager
def holds_a_with_before_try():
    with _LOCK:
        _COUNT["n"] = 1
    try:
        yield
    finally:
        pass

def not_a_context_manager():
    _LOCK.exclusive(5)
    yield
'''


def test_the_scan_reads_shapes_correctly():
    assert set(pre_yield_takers(_SHAPES)) == {"takes_before_try", "sets_a_global_before_try", "holds_a_with_before_try"}
