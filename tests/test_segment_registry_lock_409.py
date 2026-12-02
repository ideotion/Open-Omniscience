"""Row 409 writes-on condition (3), before the ``SEGMENT_WRITES_ENABLED`` flip: a bulk load's seal and give-up run their
registry steps under ``segment_write._REGISTRY_LOCK``, as every settle, reservation and rollover of the process already does.

So no settle, reservation or rollover of this process ever sees a load half-way through its ending: a row sealed but the
load still listed as live, or a file removed and its row still reserved. Each step below records whether another thread
could take the registry lock at that moment (it must not)."""

from __future__ import annotations

import threading

import pytest

from src.database import fts, segment_write
from src.database import segments as sg
from tests import test_segment_bulk as _b

data, shared = _b.data, _b.shared
_load, _row, posix_only = _b._load, _b._row, _b.posix_only


def _held_elsewhere() -> bool:
    """True when this thread holds the registry lock: another thread cannot take it now."""
    got: list[bool] = []

    def other():
        ok = segment_write._REGISTRY_LOCK.acquire(blocking=False)
        if ok:
            segment_write._REGISTRY_LOCK.release()
        got.append(ok)

    t = threading.Thread(target=other)
    t.start()
    t.join(5)
    return got == [False]


class _CountedLock:
    """The registry lock, numbering each outer hold: two steps that see the same number ran in one hold."""

    def __init__(self, real):
        self._real, self.holds, self._depth = real, 0, threading.local()

    def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
        ok = self._real.acquire(blocking, timeout)
        if ok:
            d = getattr(self._depth, "n", 0)
            if d == 0:
                self.holds += 1
            self._depth.n = d + 1
        return ok

    def release(self) -> None:
        self._depth.n -= 1
        self._real.release()

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, *exc):
        self.release()

    def hold(self) -> int | None:
        return self.holds if getattr(self._depth, "n", 0) else None


def _spy(monkeypatch, name: str, seen: dict) -> None:
    real = getattr(segment_write, name)

    def step(*a, **k):
        seen.setdefault(name, []).append(_held_elsewhere())
        return real(*a, **k)

    monkeypatch.setattr(segment_write, name, step)


@posix_only
def test_the_seal_s_registry_steps_and_the_load_s_end_are_one_step(data, shared, monkeypatch):
    load = segment_write.open_bulk_load(shared, size=10)
    with load.transaction() as t:
        _load(t, 1, 2)
    seen: dict = {}
    for name in ("record_generation", "mark_sealed", "_rewrite_claim"):
        _spy(monkeypatch, name, seen)
    assert load.seal().state == "closed"
    assert seen == {"record_generation": [True], "mark_sealed": [True], "_rewrite_claim": [True]}
    assert load.seg.seg_no not in segment_write._BULK_LOADING


@posix_only
def test_the_row_sealed_and_the_load_ended_are_one_hold_of_the_lock(data, shared, monkeypatch):
    """Opus read (#2557): the load leaves ``_BULK_LOADING`` in the very hold its row was sealed in, never a later one."""
    load = segment_write.open_bulk_load(shared, size=10)
    with load.transaction() as t:
        _load(t, 1, 2)
    lock = _CountedLock(segment_write._REGISTRY_LOCK)
    monkeypatch.setattr(segment_write, "_REGISTRY_LOCK", lock)
    holds: dict = {}
    real_sealed = segment_write.mark_sealed

    def sealed(*a, **k):
        holds["sealed"] = lock.hold()
        return real_sealed(*a, **k)

    class _Live(set):
        def discard(self, n):
            holds.setdefault("ended", lock.hold())
            super().discard(n)

    monkeypatch.setattr(segment_write, "mark_sealed", sealed)
    monkeypatch.setattr(segment_write, "_BULK_LOADING", _Live(segment_write._BULK_LOADING))
    assert load.seal().state == "closed"
    assert holds["sealed"] is not None and holds["ended"] == holds["sealed"]


@posix_only
def test_a_give_up_removes_the_file_and_abandons_the_row_under_the_lock(data, shared, monkeypatch):
    load = segment_write.open_bulk_load(shared, size=10)
    with load.transaction() as t:
        _load(t, 1, 2)
    path = data / "corpus" / load.seg.file_name
    seen: dict = {}
    _spy(monkeypatch, "mark_abandoned", seen)
    import src.database.segment_open as so

    real_free = so._free_failed

    def free(*a, **k):
        seen.setdefault("_free_failed", []).append(_held_elsewhere())
        return real_free(*a, **k)

    monkeypatch.setattr(so, "_free_failed", free)
    monkeypatch.setattr(fts, "rebuild_index", lambda con: (_ for _ in ()).throw(RuntimeError("rebuild failed")))
    with pytest.raises(RuntimeError):
        load.seal()
    assert seen == {"_free_failed": [True], "mark_abandoned": [True]}
    assert not path.exists() and _row(shared, load.seg.seg_no).state == "abandoned"
    assert load.seg.seg_no not in segment_write._BULK_LOADING


@posix_only
def test_a_load_that_fails_while_it_is_made_is_abandoned_under_the_lock(data, shared, monkeypatch):
    seen: dict = {}
    _spy(monkeypatch, "mark_abandoned", seen)

    class _Con:
        def execute(self, sql):
            raise sqlite_error

        def close(self):
            pass

    import sqlite3

    sqlite_error = sqlite3.OperationalError("disk I/O error")
    real_create = segment_write.create_bulk_segment

    def create(r, *, key=None):
        path, ident, con, encrypted = real_create(r, key=key)
        con.close()
        return path, ident, _Con(), encrypted

    import src.database.segment_open as so

    real_free = so._free_failed

    def free(*a, **k):
        seen.setdefault("_free_failed", []).append(_held_elsewhere())
        return real_free(*a, **k)

    monkeypatch.setattr(so, "_free_failed", free)
    monkeypatch.setattr(segment_write, "create_bulk_segment", create)
    with pytest.raises(sqlite3.OperationalError):
        segment_write.open_bulk_load(shared, size=10)
    assert seen == {"_free_failed": [True], "mark_abandoned": [True]}
    assert not segment_write._BULK_LOADING
    assert all(s.state != "reserved" for s in sg.registry(shared) if not s.implicit and s.seg_no >= 1)
