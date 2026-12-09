"""The atomic swap waits for in-flight corpus work instead of replacing the file under it.

MAINTAINER, 2026-08-11: "fix the single writer issue gate that doesn't cover the
restore's raw os.replace so we can do both importing and reindexing, whatever the
sequence (import first or indexing first). if a queue is sufficient, let's go for that."

THE HOLE. A restore commits with ``dispose_engine(); os.replace(working, target)``. A
thread holding a checked-out connection across that keeps writing to the OLD, now-unlinked
inode — silently lost, and a job with a durable cursor has already advanced past those
articles, so nothing goes back for them. ``pause_for_exclusive_operation``'s own docstring
names the gap: the pause "narrows, but does not eliminate, that pre-existing
swap-concurrency window".

THE SINGLE-WRITER GATE CANNOT CLOSE IT, which is why this is a second mechanism rather
than a wider use of the first: the gate is taken on FLUSH, and a re-index batch holds a
connection through its whole read-and-extract phase holding no gate at all.

THE PAIR THAT DOES: the exclusive window stops a new batch from STARTING, and the lease
proves none is IN FLIGHT. Both halves are asserted here, in both directions — an
over-eager barrier that refused a healthy import would be its own kind of damage.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
"""

import re
import threading

import pytest

from src.database.corpus_lease import active_leases, corpus_lease, wait_for_quiescence
from tests.wallclock_helpers import HANG_GUARD_S, call_on_thread


# --------------------------------------------------------------------------- #
#  the lease itself
# --------------------------------------------------------------------------- #
def test_a_lease_is_visible_while_held_and_gone_after() -> None:
    assert active_leases() == []
    with corpus_lease("reindex"):
        assert active_leases() == ["reindex"]
    assert active_leases() == []


def test_a_raising_holder_still_releases() -> None:
    """A lease that outlived its holder would wedge every future import."""
    with pytest.raises(RuntimeError), corpus_lease("reindex"):
        raise RuntimeError("batch blew up")
    assert active_leases() == []


def test_nested_leases_release_only_at_the_outermost() -> None:
    with corpus_lease("reindex"):
        with corpus_lease("reindex"):
            assert active_leases() == ["reindex"]
        assert active_leases() == ["reindex"], "the inner exit must not free the outer"
    assert active_leases() == []


# --------------------------------------------------------------------------- #
#  the wait: both directions
# --------------------------------------------------------------------------- #
def test_quiescence_is_immediate_when_nothing_holds() -> None:
    # The timeout is three times the guard: a wait that was made when nothing holds is a wait that ran to it.
    came_back, held = call_on_thread(wait_for_quiescence, timeout=3 * HANG_GUARD_S)
    assert came_back, "an idle machine was made to wait"
    assert held == []


def _batch_held_until_looked_at(looks_needed: int):
    """A batch that holds its lease until the waiter has LOOKED ``looks_needed`` times, then lets go: the wait is ended by what the waiter
    did, never by a clock, so a paused or loaded process changes nothing about it. ``(started, hook, state)``: the hook wraps the
    waiter's look at the leases (the module's ``active_leases``)."""
    entered, go, released = threading.Event(), threading.Event(), threading.Event()
    looks: list[list[str]] = []

    def worker():
        with corpus_lease("reindex"):
            entered.set()
            go.wait(HANG_GUARD_S)
        released.set()

    real = active_leases

    def watching() -> list[str]:
        held = real()
        looks.append(held)
        if len(looks) >= looks_needed:
            go.set()
        return held

    threading.Thread(target=worker, daemon=True).start()
    assert entered.wait(HANG_GUARD_S), "the batch never took its lease"
    return watching, looks, go, released


def test_it_waits_out_a_batch_that_had_already_begun(monkeypatch) -> None:
    """The whole point: a batch in flight when the import starts is waited for, not
    replaced out from under."""
    from src.database import corpus_lease as cl

    watching, looks, go, released = _batch_held_until_looked_at(3)
    assert active_leases() == ["reindex"]
    monkeypatch.setattr(cl, "active_leases", watching)
    assert wait_for_quiescence(timeout=3 * HANG_GUARD_S) == [], "it must wait, then proceed"
    assert go.is_set() and len(looks) >= 3, "it returned before the batch was waited for"
    assert released.wait(HANG_GUARD_S)


def test_the_wait_returns_early_when_the_operator_stops() -> None:
    """This wait sits PAST the restore's last abort point, so a Stop pressed during it
    would otherwise be ignored for the whole 180s and the swap would commit anyway --
    an inert Stop button on the one control the operator is watching."""
    stop = threading.Event()
    held = threading.Event()

    def worker():
        with corpus_lease("reindex"):
            held.set()
            stop.wait(5 * HANG_GUARD_S)

    threading.Thread(target=worker, daemon=True).start()
    assert held.wait(HANG_GUARD_S), "the worker never took its lease"

    try:
        # A timeout it must NOT sit out (three times the guard), the lease held until the test lets go, and a stop that is already true.
        came_back, out = call_on_thread(wait_for_quiescence, timeout=3 * HANG_GUARD_S, should_stop=lambda: True)
    finally:
        stop.set()
    assert came_back, "it waited out the timeout after a stop"
    assert out == ["reindex"], "it reports who was holding, so the caller can say so"


def test_a_stop_never_shortens_a_healthy_wait(monkeypatch) -> None:
    """The negative-space twin: should_stop returning False must leave the wait exactly as
    it was, or 'honour the stop' would quietly become 'give up early'."""
    from src.database import corpus_lease as cl

    watching, looks, go, released = _batch_held_until_looked_at(3)
    monkeypatch.setattr(cl, "active_leases", watching)
    assert wait_for_quiescence(timeout=3 * HANG_GUARD_S, should_stop=lambda: False) == []
    assert go.is_set() and len(looks) >= 3, "it returned early"
    assert released.wait(HANG_GUARD_S), "it waited the batch out rather than returning early"


def test_a_stop_during_the_wait_is_reported_as_a_stop_not_as_a_busy_writer() -> None:
    """Order matters at the swap: the abort point is re-checked BEFORE the still_held
    refusal, so a user who pressed Stop is told they stopped -- not told 'another job is
    writing to your corpus', which names the wrong cause and sends them hunting a job."""
    import inspect

    import src.backup.merge as merge

    src = inspect.getsource(merge.run_restore)
    # Row 819: the bound is ``barrier_s`` (the long patience for an owned, stoppable restore; 180 s otherwise), and the refusal's
    # words moved into ``_barrier_refusal`` (shared with the wait before the copy); the order asserted is unchanged.
    wait = src.index("_wait_for_leases_at_swap(")  # row 833: the barrier became a helper; its abort point is pinned in test_swap_waits_until_stop_row833
    recheck = src.index('_abort_point("swap")', wait)  # the SECOND one, after the wait
    refusal = src.index("RestoreRefused(_barrier_refusal(still_held", wait)
    assert wait < recheck < refusal, (
        "the post-wait abort re-check must sit between the wait and the busy-writer refusal"
    )
    # Row 823: the wait is handed a wrapper that also tells the dialog the swap is waiting; it must still return the Stop's answer.
    near = src[wait - 200 : wait + 200]
    if "should_stop=_stop_or_say_waiting" in near or "stop_or_say=_stop_or_say_waiting" in near:
        assert "def _stop_or_say_waiting() -> bool:" in src
        assert "return should_stop is not None and bool(should_stop())" in src, "the wrapper must return the Stop's answer"
    else:
        assert "should_stop=should_stop" in near, (
            "the wait must be given the stop callable, or it sits out the full timeout"
        )


def test_a_holder_that_never_finishes_is_reported_not_waited_on_forever() -> None:
    """Refusing is the safe answer; hanging is not, and swapping anyway would BE the
    data loss. The names come back so the operator learns who to stop."""
    stop = threading.Event()
    entered = threading.Event()

    def worker():
        with corpus_lease("newsletter-import"):
            entered.set()
            stop.wait(5 * HANG_GUARD_S)

    threading.Thread(target=worker, daemon=True).start()
    assert entered.wait(HANG_GUARD_S), "the holder never took its lease"
    try:
        assert wait_for_quiescence(timeout=0.3) == ["newsletter-import"]
    finally:
        stop.set()


# --------------------------------------------------------------------------- #
#  the swap consumes it, and aborts where aborting is still free
# --------------------------------------------------------------------------- #
def test_the_swap_waits_and_refuses_rather_than_replacing_under_a_writer() -> None:
    import inspect

    import src.backup.merge as merge

    src = inspect.getsource(merge.run_restore)
    # Anchored on the CALL and on the COMMIT POINT. `os.replace(working, target)` was
    # the anchor until the Windows lock fix moved that call behind
    # `_replace_live_corpus()` (MoveFileEx refuses an open DESTINATION, so the replace
    # needed the same bounded retry the side-file unlinks got). The PROPERTY is
    # unchanged -- the barrier still precedes the replace, and a timeout still aborts
    # pre-swap -- so this is a re-anchor, not a relaxation: the mutation that moves the
    # barrier after the swap still fails it.
    # No closing paren in either anchor: the quiescence call gained a `should_stop=`
    # argument once already and the replace takes a `wait_s=`, and a guard that pins an
    # argument list breaks on the next one while saying nothing about the property it is
    # named for. `_replace_live_corpus(working, target` would not match at all -- the
    # call spans a line break.
    # Re-anchored 2026-10-06 (E3): the replace is inside ONE helper shared with the repair (``swap_in_corpus``), so the call of the
    # helper is the commit point in run_restore; the ordering property is the same.
    # Re-anchored 2026-10-13 (the write-gate hold): the helper call now sits inside ``_carry_and_swap``, which holds the write gate from the
    # settings carry to the replace, so run_restore's commit point is that call; the ordering property is the same.
    # Re-anchored 2026-12-07 (row 819): the bound is now ``barrier_s``, chosen per restore; the ordering property is the same.
    # Re-anchored 2026-12-09 (row 833): the barrier is the helper ``_wait_for_leases_at_swap``; the ordering property is the same.
    CALL, SWAP = "_wait_for_leases_at_swap(", "_carry_and_swap("
    assert src.count(CALL) == 1 and src.count(SWAP) == 1
    # The barrier is INSIDE the timed swap stage (the wait is real time that stage
    # spends) but before the commit point. That ordering is the whole property: waiting
    # after the replace would protect nothing.
    assert src.index(CALL) < src.index(SWAP)
    # And it refuses through the PRE-SWAP abort, where the live corpus is byte-identical
    # -- not through a raise that lands past the commit point, where there is no undo.
    #
    # Re-anchored 2026-09-07 (deliberately, per the guard-that-anticipates-its-own-
    # supersession rule) when both barriers moved to `RestoreRefused`: the property is
    # the FAMILY, not one class name. A substring match on "RestoreAborted" could not
    # see that RestoreRefused is one of them -- and, more to the point, it would have
    # been satisfied by a comment mentioning the class. Resolving the raised name
    # against the module and checking `issubclass` is strictly stronger: it fails for a
    # raise of anything outside the family, and for no raise at all.
    between = src[src.index(CALL) : src.index(SWAP)]
    raised = re.findall(r"raise\s+([A-Za-z_][A-Za-z0-9_]*)\s*\(", between)
    assert raised, "a timeout must abort, never fall through to the swap"
    for name in raised:
        cls = getattr(merge, name, None)
        assert isinstance(cls, type) and issubclass(cls, merge.RestoreAborted), (
            f"the swap barrier raises {name!r}, which is not a pre-swap abort: a refusal "
            "here must leave the live corpus byte-identical, which is exactly what every "
            "RestoreAborted handler already relies on"
        )


def test_every_heavy_corpus_writer_takes_a_lease() -> None:
    """An enumeration is exactly what the recorded lesson says will be wrong, so it is
    asserted rather than remembered: a writer added later without a lease is a writer
    the swap cannot see."""
    import ast
    from pathlib import Path

    def bound_where(tree):
        """Scopes (module, or a function's own body) that BIND the name."""
        out = set()
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.ImportFrom)
                and node.module == "src.database.corpus_lease"
                and any(a.name == "corpus_lease" for a in node.names)
            ):
                out.add(_enclosing(tree, node))
        return out

    def _enclosing(tree, target):
        best = None
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                for child in ast.walk(node):
                    if child is target and (best is None or node.col_offset >= best.col_offset):
                        best = node
        return best.name if best is not None else "<module>"

    for mod in (
        "src/analytics/reindex_job.py",      # the whole-corpus re-index
        "src/api/backup_v2.py",              # the post-import drain
        "src/analytics/quarantine_job.py",   # the quarantine scan
        "src/ingest/import_job.py",          # the standalone .eml folder import
    ):
        tree = ast.parse(Path(mod).read_text(encoding="utf-8"))
        uses = [
            _enclosing(tree, n)
            for n in ast.walk(tree)
            if isinstance(n, ast.Call)
            and isinstance(n.func, ast.Name)
            and n.func.id == "corpus_lease"
        ]
        assert uses, f"{mod} writes to the corpus and takes no lease"
        # SCOPE, not presence. The first cut asserted the import string was somewhere in
        # the file, and a scripted edit duly put it in the wrong function -- the guard
        # passed while the use site raised NameError. Only ruff's F821 caught it.
        binds = bound_where(tree)
        for scope in uses:
            assert scope in binds or "<module>" in binds, (
                f"{mod}: corpus_lease is used in {scope}() but imported nowhere it can see"
            )


def test_the_import_queue_starts_its_newsletter_item_as_a_queue_item() -> None:
    """SUPERSEDES an absence guard here that said this job may never park AT ALL.

    That guard was right about the deadlock and wrong to express it as an absence: ONE
    ``_run`` serves both the import queue and a standalone folder import from Settings,
    and only the first is inside a window its own run opened. The standalone one must
    stand aside, and both directions are now proved BEHAVIOURALLY in
    tests/test_newsletter_import_job.py -- which is strictly stronger, and survives the
    capability existing.

    What no test of the manager alone can see is the WIRING, so it is asserted here: drop
    ``queued=True`` and the item parks on the queue's own window while the queue waits on
    the item.

    READS THE CALL, NOT THE TEXT. The first cut asserted ``"queued=True" in body`` and
    PASSED the mutation that drops the argument -- satisfied by the comment above the call
    explaining why the argument is there. The recorded trap is a "must be gone" guard
    tripping on the comment that records a removal (a false red); this is its mirror, and
    the worse one, because a "must be present" guard satisfied by its own explanation
    fails OPEN and stays green forever. Rewording the comment is not the fix -- that
    comment is what a future session reads before deleting the argument.
    """
    import ast
    from pathlib import Path

    tree = ast.parse(Path("src/backup/import_queue.py").read_text(encoding="utf-8"))
    fn = next(
        (n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "_run_newsletters"),
        None,
    )
    assert fn is not None, "_run_newsletters not found"
    starts = [
        c
        for c in ast.walk(fn)
        if isinstance(c, ast.Call) and isinstance(c.func, ast.Attribute) and c.func.attr == "start"
    ]
    assert starts, "the queue no longer starts the import manager here"
    for call in starts:
        assert any(
            k.arg == "queued" and isinstance(k.value, ast.Constant) and k.value.value is True
            for k in call.keywords
        ), "a queue item that stands aside waits on a window its own run opened"


def test_the_task_manager_says_parked_rather_than_showing_a_frozen_counter(monkeypatch) -> None:
    """``parked_for_exclusive`` was published FOR this row -- the manager's own comment
    says a frozen counter "is exactly the signature of the stall this yielding was added
    to avoid" -- and the row never read it, so a deliberate pause and a hang looked the
    same. Both directions, because a job that is genuinely running must not be labelled
    paused."""
    import src.analytics.reindex_job as rj
    from src.api.jobs import _reindex_jobs

    def _mgr(**over):
        base = {"state": "running", "running": True, "articles_total": 100,
                "articles_done": 3, "percent": 3.0, "prune_after": True,
                "eta_seconds": None, "tally": {}, "error": None,
                "parked_for_exclusive": False}
        base.update(over)
        return type("M", (), {"status": staticmethod(lambda: base)})()

    monkeypatch.setattr(rj, "get_reindex_manager", lambda: _mgr(parked_for_exclusive=True))
    assert _reindex_jobs()[0]["label"].startswith("Paused for an import")

    monkeypatch.setattr(rj, "get_reindex_manager", lambda: _mgr())
    label = _reindex_jobs()[0]["label"]
    assert not label.startswith("Paused"), "a working job must not be labelled paused"
    assert label.startswith("Re-indexing the corpus")


def test_the_standalone_import_row_says_parked_too(monkeypatch) -> None:
    """The same reading for the folder import, worded for a row that IS an import: what
    it stands aside for is specifically a CORPUS import, and "paused for an import" on an
    import row would read as a contradiction."""
    import src.ingest.import_job as ij
    from src.api.jobs import _import_jobs

    def _mgr(**over):
        base = {"state": "running", "running": True, "files_total": 40, "files_done": 3,
                "percent": 7.5, "folder": "/data/nl", "eta_seconds": None, "tally": {},
                "error": None, "parked_for_exclusive": False}
        base.update(over)
        return type("M", (), {"status": staticmethod(lambda: base)})()

    monkeypatch.setattr(ij, "get_import_manager", lambda: _mgr(parked_for_exclusive=True))
    assert _import_jobs()[0]["label"].startswith("Paused for a corpus import")

    monkeypatch.setattr(ij, "get_import_manager", lambda: _mgr())
    label = _import_jobs()[0]["label"]
    assert not label.startswith("Paused"), "a working job must not be labelled paused"
    assert label.startswith("Importing newsletters from")


def test_the_import_asks_before_piling_onto_a_running_writer() -> None:
    """The Collect button has always asked; the import never did, so a re-index quietly
    parked with no word about why its counter stopped."""

    from tests.js_source_helper import app_js, function_body, strip_comments

    app = app_js()
    run = strip_comments(function_body(app, "_uxImRun"))
    assert "arbitrate(" in run, "the import must consult the arbitration ask"
    assert "import-queue/start" in run
    assert run.index("arbitrate(") < run.index("import-queue/start"), (
        "asking after starting would be theatre"
    )
    # The ask names the honest answer: parking loses nothing. Keyed, so it ships x12.
    assert "resumes afterwards" in run


def test_the_arbitration_no_longer_calls_a_db_collision_a_network_task() -> None:
    """It fires ONLY on db_writers_busy, and a re-index is not a network task. Re-keyed
    rather than reworded around, so the twelve reviewed translations carry the new claim
    instead of one being orphaned."""
    import json
    from pathlib import Path

    from tests.js_source_helper import app_js, function_body, strip_comments

    app = app_js()
    arb = strip_comments(function_body(app, "arbitrate"))
    assert "Another network task is running:" not in arb
    # Keyed without its colon since the 2026-09-27 re-walk (O-5): the reader's separator
    # comes from ooLabelText, so zh no longer reads "…数据库： re-index".
    assert 'ooLabelText(t("Another job is writing to the database"), busy)' in arb
    for loc in sorted(Path("src/static/locales").glob("*.json")):
        d = json.loads(loc.read_text(encoding="utf-8"))
        assert "Another network task is running:" not in d, f"{loc.name} still carries the old key"
        assert d.get("Another job is writing to the database"), f"{loc.name} is missing the new one"


def test_the_quarantine_scan_now_stands_aside_for_an_import() -> None:
    """It had no awareness of the window at all — another entry point added after the
    'gate every entry point' ruling, and so the one it missed."""
    from pathlib import Path

    from tests.js_source_helper import python_function_source

    body = Path("src/analytics/quarantine_job.py").read_text(encoding="utf-8")
    # Scoped to the LOOP, not the file: asserting the helper merely exists is satisfied
    # by its own definition, so deleting the park and keeping the function would pass.
    run = python_function_source(body, "_run")
    assert "_import_owns_the_machine()" in run, "the scan loop must consult the window"
    assert "self._stop.wait(" in run, "and wait on the stop event, so cancel stays instant"
