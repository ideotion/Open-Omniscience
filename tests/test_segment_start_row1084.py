"""Row 1084 (Plan, item 6): the start of the library parts (the sweeps, then the registry read) runs off the unlock request,
in its own thread. Until it ends no reader lists the parts and no import writes a new part; a crash during a sweep leaves
files only in states the next sweep handles."""
from __future__ import annotations

import os
import threading
from pathlib import Path

import pytest

from src.database import segment_open, segment_write
from src.database.segment_open import SegmentError
from tests.os_scope import scope_os
from tests.test_segment_abandoned_sweep_row1087 import _crashed_load, _factory, data, shared  # noqa: F401 - fixtures

posix_only = pytest.mark.skipif(os.name != "posix", reason="links and inode checks (POSIX)")


class _Crash(BaseException):
    """The process dying at that point: nothing after it runs."""


@pytest.fixture()
def held_start(monkeypatch):
    """A start whose first sweep waits until the test lets it go."""
    go = threading.Event()
    entered = threading.Event()
    real = segment_open.sweep_recovery_leftovers

    def slow() -> int:
        entered.set()
        assert go.wait(30)
        return real()

    monkeypatch.setattr(segment_open, "sweep_recovery_leftovers", slow)
    yield go, entered
    go.set()
    assert segment_open.wait_started(30)


@posix_only
def test_the_unlock_does_not_wait_and_nothing_lists_the_parts_until_the_start_ends(data, shared, held_start):  # noqa: F811
    go, entered = held_start
    segment_open.start_in_background(_factory(data))
    assert entered.wait(10)
    assert segment_open.starting()
    assert segment_open.current_set() is None
    assert segment_open.segments_closed(), "no read is called exact while the start runs"
    assert segment_open.current_status()["registry"] == "starting"
    assert segment_open.current_status()["total"] is None, "the number of parts is not known yet, never 0"
    go.set()
    assert segment_open.wait_started(30)
    assert not segment_open.starting()
    assert segment_open.current_status().get("registry") != "starting"


@posix_only
def test_no_new_part_is_written_before_the_start_ends(data, shared, held_start, monkeypatch):  # noqa: F811
    go, entered = held_start
    monkeypatch.setattr(segment_write, "START_WAIT_S", 0.2)
    segment_open.start_in_background(_factory(data))
    assert entered.wait(10)
    with pytest.raises(SegmentError, match="still being opened"):
        segment_write.open_bulk_load(shared, size=50)
    go.set()
    assert segment_open.wait_started(30)
    load = segment_write.open_bulk_load(shared, size=50)
    load.abandon()


@posix_only
def test_a_failed_start_still_ends(data, monkeypatch):  # noqa: F811
    def boom(_factory=None):
        raise RuntimeError("registry gone")

    monkeypatch.setattr(segment_open, "start_background_open", boom)
    segment_open.start_in_background()
    assert segment_open.wait_started(10)
    assert not segment_open.starting()


@posix_only
@pytest.mark.parametrize("crash_at", ["sidecar", "file", "unlink", "after_unlink"])
def test_a_crash_during_the_sweep_leaves_what_the_next_sweep_removes(data, shared, monkeypatch, crash_at):  # noqa: F811
    _load, path = _crashed_load(shared, None)
    Path(str(path) + "-journal").write_bytes(b"\xd9\xd5\x05\xf9\x20\xa1\x63\xd7" + os.urandom(504))  # a hot journal
    real_over, real_unlink = segment_open._overwrite_whole, os.unlink

    def over(name, dfd, folder, ident):
        ok = real_over(name, dfd, folder, ident)
        if (crash_at == "sidecar" and name.endswith("-journal")) or (crash_at == "file" and name == path.name):
            raise _Crash
        return ok

    def unlink(p, *a, **kw):
        if crash_at == "unlink" and str(p).endswith(path.name):
            raise _Crash
        real_unlink(p, *a, **kw)
        if crash_at == "after_unlink" and str(p).endswith(path.name):
            raise _Crash

    monkeypatch.setattr(segment_open, "_overwrite_whole", over)
    scope_os(monkeypatch, segment_open, unlink=unlink)
    with pytest.raises(_Crash):
        segment_open.sweep_abandoned_loads(_factory(data))
    monkeypatch.undo()
    monkeypatch.setattr(segment_open, "SEGMENT_WRITES_ENABLED", True)
    monkeypatch.setattr(segment_open, "_shared_is_encrypted", lambda: False)
    monkeypatch.setenv("OO_DATA_DIR", str(data))
    segment_open.sweep_abandoned_loads(_factory(data))
    assert not path.exists(), crash_at
    assert not any(Path(str(path) + s).exists() for s in segment_open._SIDECARS), crash_at


def test_a_backup_waits_for_the_start_before_any_gate_and_refuses_when_it_has_not_ended(tmp_path, monkeypatch):
    """Reader C (#2700): the wait is at the backup's entry, never under the freeze; refused with nothing written."""
    from src.backup import stream_backup
    from src.backup.volumes import VolumeError

    monkeypatch.setattr(segment_open, "wait_started", lambda _t: False)
    dest = tmp_path / "dest"
    with pytest.raises(VolumeError, match="still being opened"):
        stream_backup.write_stream_backup(dest, "not a real passphrase")
    assert not dest.exists()
