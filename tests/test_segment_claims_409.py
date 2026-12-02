"""Row 409 writes-on condition (4): the writer's own reservation holds a claim, and a claim kept because its owner
cannot be judged is findable.

(a) ``_start_segment`` reserves, makes and opens the next segment. Between the reservation and ``mark_open`` the row is
``reserved`` with a file that proves nothing yet, so ANOTHER process's settle would abandon it; the reservation is now
named in this process's claim file, as a bulk load's is (stage 4a).
(b) A claim whose owner reads ``unknown`` (another host on a shared drive, this computer under an earlier name) holds its
reservations until the operator deletes the file (R489's stated limit, the corpus-lease precedent): one WARNING per claim
file per process names the file and the rule."""
from __future__ import annotations

import json
import logging
import os
import sqlite3
from pathlib import Path

import pytest

from src.database import at_rest_state, segment_open, segment_write
from src.database import segments as sg
from tests._app_engine import app_sqlite_engine

posix_only = pytest.mark.skipif(os.name != "posix", reason="a real second process and its claim file (POSIX)")


@pytest.fixture()
def data(tmp_path, monkeypatch) -> Path:
    d = tmp_path / "OOS data"
    d.mkdir()
    (d / at_rest_state.RECORD_NAME).write_text(json.dumps({"version": 1, "stores": {}}), encoding="utf-8")
    monkeypatch.setenv("OO_DATA_DIR", str(d))
    import src.api.unlock as unlock

    monkeypatch.setattr(unlock, "main_db_path", lambda **_: d / "open_omniscience.db")
    monkeypatch.setattr(segment_open, "SEGMENT_WRITES_ENABLED", True)
    monkeypatch.setattr(segment_open, "_shared_is_encrypted", lambda: False)
    monkeypatch.setattr(segment_write, "_WARNED_CLAIMS", set(), raising=False)
    return d


@pytest.fixture()
def shared(data):
    from src.database.models import Base

    path = data / "open_omniscience.db"
    eng = app_sqlite_engine(path)
    Base.metadata.create_all(eng)
    eng.dispose()
    con = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
    yield con
    segment_write._BULK_LOADING.clear()
    getattr(segment_write, "_STARTING", set()).clear()
    segment_write._RESERVING[0] = False
    con.close()


def _row(shared, seg_no: int) -> sg.Segment:
    return next(s for s in sg.registry(shared) if s.seg_no == seg_no)


def _claims(data: Path) -> list[Path]:
    return sorted((data / "leases").glob("segment-load.*.claim")) if (data / "leases").exists() else []


# --- (a) the writer's reservation holds a claim ------------------------------------------------------------------------

_CHILD = r"""
import os, sqlite3, sys
from pathlib import Path
d = Path(os.environ["OO_DATA_DIR"])
import src.api.unlock as unlock
unlock.main_db_path = lambda **_: d / "open_omniscience.db"
from src.database import segment_open, segment_write
segment_open.SEGMENT_WRITES_ENABLED = True
segment_open._shared_is_encrypted = lambda: False
real = segment_write.create_segment
def paused(r, *, key=None):
    print(r.seg_no, flush=True)  # reserved, the file not made yet: the parent settles now
    sys.stdin.readline()
    return real(r, key=key)
segment_write.create_segment = paused
con = sqlite3.connect(d / "open_omniscience.db", isolation_level=None, check_same_thread=False)
try:
    w = segment_write.open_writer(con)
except Exception as exc:
    print("refused", type(exc).__name__, flush=True)
else:
    print("opened", w.seg.seg_no, flush=True)
    w.close()
sys.stdin.readline()
"""


@posix_only
def test_another_process_s_settle_never_abandons_a_segment_being_started(data, shared):
    import subprocess
    import sys

    child = subprocess.Popen([sys.executable, "-c", _CHILD], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
                             env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1])})
    try:
        seg_no = int(child.stdout.readline())
        assert _row(shared, seg_no).state == "reserved"
        assert len(_claims(data)) == 1, "the child's reservation is named in its claim before its file exists"
        segment_write._settle(shared, None)  # a settle in THIS process, which knows nothing of the child's start
        assert _row(shared, seg_no).state == "reserved", "another process's segment being started is left alone"
        child.stdin.write("\n")
        child.stdin.flush()
        assert child.stdout.readline().split() == ["opened", str(seg_no)]
        assert _row(shared, seg_no).state == "open"
        assert _claims(data) == [], "the claim goes once the segment is open"
    finally:
        child.kill()
        child.wait(10)


@posix_only
def test_the_claim_names_the_segment_while_it_starts_and_is_gone_after(data, shared, monkeypatch):
    seen = []
    real = segment_write.create_segment

    def watching(r, *, key=None):
        (claim,) = _claims(data)
        seen.append((r.seg_no, json.loads(claim.read_text(encoding="utf-8"))))
        return real(r, key=key)

    monkeypatch.setattr(segment_write, "create_segment", watching)
    w = segment_write.open_writer(shared)
    w.close()
    ((seg_no, rec),) = seen
    assert rec["seg_nos"] == [seg_no] and rec["reserving"] is False
    assert _claims(data) == [] and not segment_write._STARTING


def test_a_failed_create_drops_the_claim_and_the_next_settle_abandons_the_row(data, shared, monkeypatch):
    def failing(r, *, key=None):
        raise sg.SegmentError("disk full")

    monkeypatch.setattr(segment_write, "create_segment", failing)
    with pytest.raises(sg.SegmentError):
        segment_write.open_writer(shared)
    (row,) = [s for s in sg.registry(shared) if s.seg_no >= 1]
    assert row.state == "reserved" and _claims(data) == [] and not segment_write._STARTING
    segment_write._settle(shared, None)
    assert _row(shared, row.seg_no).state == "abandoned"


def test_no_segment_is_started_when_this_process_cannot_be_recorded(data, shared, monkeypatch):
    """The stated side effect: as a bulk load, the writer's reservation is refused before anything is reserved when the
    owner record is empty (psutil failed)."""
    from src.safety import process_owner

    monkeypatch.setattr(process_owner, "owner_record", lambda: {})
    with pytest.raises(sg.SegmentError, match="no segment is reserved"):
        segment_write.open_writer(shared)
    assert [s for s in sg.registry(shared) if s.seg_no >= 1] == []
    assert _claims(data) == [] and not segment_write._RESERVING[0]


# --- (b) a claim kept as "unknown" is named once, and deleting it releases the row ------------------------------------

def test_a_claim_from_another_host_is_kept_warned_once_and_released_when_deleted(data, shared, caplog):
    from src.safety import process_owner

    load = segment_write.open_bulk_load(shared, size=10)
    seg_no = load.seg.seg_no
    load._con.close()
    segment_write._BULK_LOADING.clear()
    segment_write._rewrite_claim()  # this process's own claim goes; only the foreign one speaks for the row now
    owner = process_owner.owner_record()
    record = {**owner, "host": "another-host.invalid", "process": "f" * 32, "seg_nos": [seg_no], "reserving": False}
    assert process_owner.record_state(record, machine=process_owner.machine_tag()) == "unknown"
    foreign = data / "leases" / ("segment-load." + "f" * 32 + ".claim")
    foreign.write_text(json.dumps(record), encoding="utf-8")

    with caplog.at_level(logging.WARNING, logger=segment_write.__name__):
        segment_write._settle(shared, None)
        segment_write._settle(shared, None)
    assert _row(shared, seg_no).state == "reserved", "a claim whose owner cannot be judged holds its reservation"
    warned = [r for r in caplog.records if r.levelno == logging.WARNING and foreign.name in r.getMessage()]
    assert len(warned) == 1, "one warning per claim file, not one per settle"
    text = warned[0].getMessage()
    assert "Delete it only if that server is not running." in text
    assert "may still be in use" in text, "never implies the file is certainly stale"
    assert "holds back the recovery of every reserved segment" in text
    assert "another-host" not in text and str(data) not in text and str(owner["pid"]) not in text, "no host, path or pid"

    foreign.unlink()
    segment_write._settle(shared, None)
    assert _row(shared, seg_no).state == "abandoned", "once the operator deletes the file, the next settle settles the row"


# --- the claim's writes on Windows: a replace refused while another process reads the file ----------------------------

def _refusing(monkeypatch, refuse):
    """``file_lock.atomic_replace`` raising ``PermissionError`` on the calls ``refuse(n)`` names (n counts from 1)."""
    from src.safety import file_lock

    real = file_lock.atomic_replace
    calls = []

    def replace(*a, **k):
        calls.append(1)
        if refuse(len(calls)):
            raise PermissionError("the file is open in another process")
        return real(*a, **k)

    monkeypatch.setattr(file_lock, "atomic_replace", replace)
    monkeypatch.setattr(segment_write, "_CLAIM_RETRY_WAITS_S", (0.0,) * len(segment_write._CLAIM_RETRY_WAITS_S))
    return calls


def test_the_retry_is_bounded_well_under_a_second():
    waits = segment_write._CLAIM_RETRY_WAITS_S
    assert len(waits) == 4 and sum(waits) < 0.5


def _during_create(monkeypatch, data):
    seen = []
    real = segment_write.create_segment

    def watching(r, *, key=None):
        (claim,) = _claims(data)
        seen.append((r.seg_no, json.loads(claim.read_text(encoding="utf-8"))))
        return real(r, key=key)

    monkeypatch.setattr(segment_write, "create_segment", watching)
    return seen


@posix_only
def test_a_first_write_refused_once_is_retried(data, shared, monkeypatch):
    calls = _refusing(monkeypatch, lambda n: n == 1)
    seen = _during_create(monkeypatch, data)
    segment_write.open_writer(shared).close()
    ((seg_no, rec),) = seen
    assert rec["seg_nos"] == [seg_no] and rec["reserving"] is False
    assert len(calls) == 3, "first write: refused, then written; second write: written"
    assert _row(shared, seg_no).state == "open" and _claims(data) == []


def test_a_first_write_refused_every_time_reserves_nothing(data, shared, monkeypatch):
    calls = _refusing(monkeypatch, lambda n: True)
    with pytest.raises(PermissionError):
        segment_write.open_writer(shared)
    assert len(calls) == 1 + len(segment_write._CLAIM_RETRY_WAITS_S)
    assert [s for s in sg.registry(shared) if s.seg_no >= 1] == []
    assert _claims(data) == [] and not segment_write._RESERVING[0] and not segment_write._STARTING


@posix_only
def test_a_second_write_refused_once_is_retried(data, shared, monkeypatch):
    _refusing(monkeypatch, lambda n: n == 2)
    seen = _during_create(monkeypatch, data)
    segment_write.open_writer(shared).close()
    ((seg_no, rec),) = seen
    assert rec["seg_nos"] == [seg_no] and rec["reserving"] is False
    assert _row(shared, seg_no).state == "open" and _claims(data) == []


@posix_only
def test_a_second_write_refused_every_time_leaves_the_reserving_claim_and_the_start_goes_on(data, shared, monkeypatch):
    """The claim on disk still says ``reserving: true``: every other process's settle leaves every reserved row alone,
    this one included, so the row is never unclaimed; the start goes on and the claim is removed once it is open."""
    _refusing(monkeypatch, lambda n: n >= 2)
    seen = _during_create(monkeypatch, data)
    w = segment_write.open_writer(shared)
    w.close()
    ((seg_no, rec),) = seen
    assert rec["reserving"] is True, "the first write's claim covers the row"
    assert _row(shared, seg_no).state == "open"
    assert _claims(data) == [] and not segment_write._STARTING and not segment_write._RESERVING[0]
