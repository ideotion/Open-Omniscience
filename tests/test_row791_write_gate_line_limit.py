"""Row 791: the write gate's two warning lines are rate-limited per holder, and the stack names no absolute path.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

THE FLOOD (field read of 2026-12-06). On stores where one writer holds the gate most of the time, ``database.writer`` wrote a
"held" line with a stack and a "released" line for every hold at or past the threshold: 522 to 1,331 of the 2,000 log records an
instance keeps, so the failures of everything else left the log within hours. And the stack printed each file as the interpreter
has it: for an install under a home folder, the account's name, into every bundle.

WHAT THESE PIN. One line of each kind per holder per ``HOLD_LINE_EVERY_S``; the next line says how many were not written and the
longest of them; another holder is not silenced by the first; what the gate and the journal RECORD does not change; and no frame of
the stack is an absolute path.
"""

from __future__ import annotations

import logging
import os
import re
import threading
import time

import pytest

import src.database.writer as writer
from src.database.writer import WriterGate, watchdog_tick


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    monkeypatch.setenv("OO_WRITE_GATE_WARN_S", "0.01")
    monkeypatch.setattr(writer, "_RELEASE_LINE_FLOOR_S", 0.0)
    monkeypatch.setattr(writer, "_HOLD_LINES", {})


def _hold(gate: WriterGate, seconds: float, name: str) -> None:
    done = threading.Event()

    def _run() -> None:
        gate.acquire()
        time.sleep(seconds)
        gate.release()
        done.set()

    t = threading.Thread(target=_run, name=name)
    t.start()
    assert done.wait(30)
    t.join(timeout=30)


def _released(caplog, holder: str) -> list[str]:
    return [r.getMessage() for r in caplog.records
            if r.getMessage().startswith("write gate released after") and f" by '{holder}'" in r.getMessage()]


def _held(caplog, holder: str) -> list[str]:
    return [r.getMessage() for r in caplog.records
            if r.getMessage().startswith("write gate held") and f" by '{holder}'" in r.getMessage()]


def test_the_release_line_is_written_once_per_holder_per_interval_with_the_count_of_the_rest(monkeypatch, caplog):
    gate = WriterGate()
    with caplog.at_level(logging.WARNING, logger=writer._LOG.name):
        for _ in range(4):
            _hold(gate, 0.05, "oo-flood")
        assert len(_released(caplog, "oo-flood")) == 1, "four long holds inside one interval: one line"
        # the interval passes
        writer._HOLD_LINES[("released", "oo-flood")][0] -= writer.HOLD_LINE_EVERY_S
        _hold(gate, 0.05, "oo-flood")
    lines = _released(caplog, "oo-flood")
    assert len(lines) == 2
    m = re.search(r"\(\+(\d+) more by this holder since its last line, not logged, the longest (\d+\.\d)s", lines[1])
    assert m is not None, lines[1]
    assert int(m.group(1)) == 3 and float(m.group(2)) >= 0.05
    assert "more by this holder" not in lines[0], "the first line has nothing to count"


def test_another_holder_is_not_silenced_by_the_first(caplog):
    gate = WriterGate()
    with caplog.at_level(logging.WARNING, logger=writer._LOG.name):
        _hold(gate, 0.05, "oo-first")
        _hold(gate, 0.05, "oo-first")
        _hold(gate, 0.05, "oo-second")
    assert len(_released(caplog, "oo-first")) == 1 and len(_released(caplog, "oo-second")) == 1


def test_the_watchdog_line_is_limited_the_same_way_and_a_hold_is_counted_once(caplog):
    gate = WriterGate()

    def long_hold() -> None:
        gate.acquire()
        try:
            time.sleep(0.05)
            first = watchdog_tick(gate, None)
            assert first is not None, "the hold is past the threshold: it is noticed, written or not"
            assert watchdog_tick(gate, first) == first  # a second sample of the same hold
        finally:
            gate.release()

    with caplog.at_level(logging.WARNING, logger=writer._LOG.name):
        for _ in range(3):
            t = threading.Thread(target=long_hold, name="oo-watched")
            t.start()
            t.join(timeout=30)
        assert len(_held(caplog, "oo-watched")) == 1
        assert writer._HOLD_LINES[("held", "oo-watched")][1] == 2, "two holds not written, each counted once (not once per sample)"
        writer._HOLD_LINES[("held", "oo-watched")][0] -= writer.HOLD_LINE_EVERY_S
        t = threading.Thread(target=long_hold, name="oo-watched")
        t.start()
        t.join(timeout=30)
    lines = _held(caplog, "oo-watched")
    assert len(lines) == 2 and "(+2 more by this holder since its last line" in lines[1]
    assert "-- stack:" in lines[1], "a line that is written still carries its stack"


def test_what_the_gate_records_does_not_change(caplog):
    """The limit is on the LOG. The gate's own counts (the diagnostics' source) see every hold."""
    gate = WriterGate()
    with caplog.at_level(logging.WARNING, logger=writer._LOG.name):
        for _ in range(3):
            _hold(gate, 0.05, "oo-counted")
    s = gate.stats()
    assert s["grants"] == 3 and s["max_hold_s"] >= 0.05 and s["max_hold_holder"] == "oo-counted"
    assert len(_released(caplog, "oo-counted")) == 1


def test_the_table_of_holders_is_bounded(monkeypatch):
    monkeypatch.setattr(writer, "_HOLD_LINES_MAX", 3)
    for i in range(10):
        writer._hold_line_due("released", f"oo-{i}", 1.0)
    assert len(writer._HOLD_LINES) <= 4, "three names and the shared entry"
    assert ("released", writer._OTHER_HOLDERS) in writer._HOLD_LINES
    assert writer._HOLD_LINES[("released", writer._OTHER_HOLDERS)][1] == 6, "the holders past the bound are counted together"


def test_a_stale_name_gives_its_slot_to_a_new_holder(monkeypatch):
    """A full table of names whose last line is older than the interval does not push every new holder into ``(others)``: the
    oldest stale entry is replaced, so the new holder's first long hold is written."""
    monkeypatch.setattr(writer, "_HOLD_LINES_MAX", 3)
    # the first other holder takes the shared entry and writes; later ones would be counted and silenced
    for i in range(4):
        writer._hold_line_due("released", f"oo-old-{i}", 1.0)
    writer._HOLD_LINES[("released", "oo-old-0")][0] -= writer.HOLD_LINE_EVERY_S + 20  # the oldest stale entry
    writer._HOLD_LINES[("released", "oo-old-1")][0] -= writer.HOLD_LINE_EVERY_S + 10  # stale, younger
    assert writer._hold_line_due("released", "oo-new", 70.0) == (True, 0, 0.0), "the new holder's first long hold is written"
    assert ("released", "oo-new") in writer._HOLD_LINES and ("released", "oo-old-0") not in writer._HOLD_LINES
    assert ("released", "oo-old-1") in writer._HOLD_LINES, "only the oldest stale entry goes"
    assert writer._hold_line_due("released", "oo-newer", 70.0) == (True, 0, 0.0)
    assert ("released", "oo-old-1") not in writer._HOLD_LINES and ("released", "oo-old-2") in writer._HOLD_LINES
    assert writer._HOLD_LINES[("released", writer._OTHER_HOLDERS)][1] == 0, "nothing was counted under the shared entry"
    # a full table with no stale name still shares the one limit
    assert writer._hold_line_due("released", "oo-newest", 70.0) == (False, 0, 0.0)
    assert writer._HOLD_LINES[("released", writer._OTHER_HOLDERS)][1] == 1


def test_the_stack_names_no_absolute_path_and_keeps_the_frames(caplog):
    """Each frame's file is ``src/...``, a path below site-packages or a bare file name: never the folder the app is installed in
    (under a home folder that is the account's name)."""
    gate = WriterGate()
    seen: list[str] = []

    def long_hold() -> None:
        gate.acquire()
        try:
            time.sleep(0.05)
            seen.append(writer._holder_stack(threading.get_ident()))
        finally:
            gate.release()

    t = threading.Thread(target=long_hold, name="oo-stack")
    t.start()
    t.join(timeout=30)
    stack = seen[0]
    files = re.findall(r'File "([^"]+)", line \d+, in ', stack)
    assert files, stack
    for f in files:
        assert not os.path.isabs(f) and not re.match(r"[A-Za-z]:[\\/]", f), f
    assert "src/database/writer.py" in files, "the app's own frame, relative to the app"
    assert "threading.py" in files, "a standard-library frame is its file name"
    root = os.path.dirname(os.path.dirname(os.path.abspath(writer.__file__)))
    assert os.path.dirname(root) not in stack and os.path.expanduser("~") not in stack
    assert "in long_hold" in stack and "in _holder_stack" in stack, "the functions are still named"
    assert "seen.append(writer._holder_stack(threading.get_ident()))" in stack, "and the source line is still printed"


def test_the_logged_watchdog_line_carries_the_relative_stack(caplog):
    gate = WriterGate()

    def long_hold() -> None:
        gate.acquire()
        try:
            time.sleep(0.05)
            watchdog_tick(gate, None)
        finally:
            gate.release()

    with caplog.at_level(logging.WARNING, logger=writer._LOG.name):
        t = threading.Thread(target=long_hold, name="oo-logged-stack")
        t.start()
        t.join(timeout=30)
    (line,) = _held(caplog, "oo-logged-stack")
    root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(writer.__file__))))
    assert root not in line and 'File "src/database/writer.py"' in line


def test_a_stack_for_a_thread_that_is_gone_is_empty():
    assert writer._holder_stack(None) == "" and writer._holder_stack(-1) == ""
