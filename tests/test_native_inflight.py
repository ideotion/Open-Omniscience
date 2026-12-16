"""The native in-flight black box: what a killed process leaves, and what the next boot may claim from it."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from src.monitoring import native_inflight as ni

_ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def _data(tmp_path, monkeypatch):
    monkeypatch.setenv("OO_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(ni, "_path", lambda: str(tmp_path / "diagnostics" / ni.FILE_NAME))
    ni._reset_for_tests()
    yield tmp_path
    ni._reset_for_tests()


def _rec(pid=7, boot="b" * 36, slots=None, wrote=1_700_000_000):
    raw = bytearray(ni.SIZE)
    ni._HEAD.pack_into(raw, 0, ni._MAGIC, ni._VERSION, pid, boot.encode(), wrote)
    for i, (f, e) in enumerate(slots or []):
        ni._SLOT.pack_into(raw, ni._HEAD.size + i * ni._SLOT.size, f, e)
    return bytes(raw)


def test_three_outcomes_are_distinct():
    b = "b" * 36
    a = ni.report(7, b, _rec(slots=[(0, 0)] * 4))
    n = ni.report(7, b, _rec(slots=[(0, 5), (0, 2)]))
    f = ni.report(7, b, _rec(slots=[(0, 5), (2, 3), (0, 0), (1, 1)]))
    assert a["result"] == "no-calls-recorded"
    assert n["result"] == "none-in-flight" and n["calls_entered"] == 7
    assert f["result"] == "in-flight" and f["counts"] == {"connect": 2, "duckdb": 1}
    assert a["as_of"] == "2023-11-14T22:13:20Z"


def test_stale_pid_or_boot_never_reports_counts():
    raw = _rec(slots=[(3, 3)])
    assert ni.report(8, "b" * 36, raw) == {"result": "other-session", "why": "pid differs"}
    r = ni.report(7, "c" * 36, raw)
    assert r == {"result": "other-session", "why": "boot differs"}
    assert "counts" not in r
    assert ni.report(None, "b" * 36, raw)["result"] == "other-session"
    assert ni.report(True, "b" * 36, raw)["result"] == "other-session"


def test_unknown_boot_is_flagged_not_assumed():
    r = ni.report(7, None, _rec(slots=[(1, 1)]))
    assert r["result"] == "in-flight" and r["boot_unchecked"] is True


def test_absent_and_unreadable():
    assert ni.report(7, "b", None) == {"result": "absent"}
    assert ni.report(7, "b", b"junk" * 40)["result"] == "unreadable"
    assert ni.report(7, "b", _rec()[:20])["result"] == "unreadable"
    bad = bytearray(_rec())
    bad[8] = 9
    assert ni.report(7, "b", bytes(bad))["result"] == "unreadable"


def test_worst_case_report_fits_budget():
    slots = [(4_000_000_000, 4_000_000_000)] * 4
    r = ni.report(7, "b" * 36, _rec(slots=slots))
    member = lambda x: len(json.dumps({"native_in_flight": x}, separators=(",", ":"))) - 2  # noqa: E731 - the key counts, braces do not
    assert member(r) <= ni.REPORT_BYTES_BUDGET
    r["boot_unchecked"] = True
    assert member(r) <= ni.REPORT_BYTES_BUDGET


def test_context_manager_counts_and_does_not_swallow(_data):
    with ni.native_call("dns"), ni.native_call("dns"):
        mm = ni._STATE["map"]
        assert ni.read_record(bytes(mm[:]))["slots"][0] == (2, 2)
    assert ni.read_record(bytes(ni._STATE["map"][:]))["slots"][0] == (0, 2)
    with pytest.raises(KeyError), ni.native_call("connect"):
        raise KeyError("body")
    assert ni.read_record(bytes(ni._STATE["map"][:]))["slots"][1] == (0, 1)


def test_an_interrupt_between_the_bump_and_the_return_does_not_leave_the_slot_in_flight(_data, monkeypatch):
    """``__exit__`` never runs for an entry that raised, so a Ctrl-C landing after the bump would read "in flight" until restart."""
    real = ni._bump

    def bump_then_interrupt(slot, delta):
        real(slot, delta)
        if delta > 0:
            raise KeyboardInterrupt

    monkeypatch.setattr(ni, "_bump", bump_then_interrupt)
    with pytest.raises(KeyboardInterrupt), ni.native_call("dns"):
        raise AssertionError("the body must not run")
    assert ni.read_record(bytes(ni._STATE["map"][:]))["slots"][0] == (0, 1), "entered once, nothing left in flight"


def test_unknown_slot_and_unavailable_file_are_noops(_data, monkeypatch):
    with ni.native_call("nope"):
        pass
    assert ni._STATE["map"] is None
    ni._reset_for_tests()
    monkeypatch.setattr(ni, "_path", lambda: str(_data / "file" / "x" / "\0bad"))
    with ni.native_call("dns"):
        pass
    assert ni._STATE["map"] is None and ni._STATE["failed"]


_CHILD = textwrap.dedent(
    """
    import os, sys
    from src.monitoring import native_inflight as ni
    ni._path = lambda: sys.argv[1]
    mode = sys.argv[2]
    ctx = ni.native_call("duckdb"); ctx.__enter__()
    print(os.getpid(), flush=True)
    if mode == "abort":
        os.abort()
    elif mode == "kill":
        os.kill(os.getpid(), 9)
    """
)


# Signals by name: signal.SIGKILL does not exist on Windows, and reading it here would fail the whole module's collection there.
@pytest.mark.skipif(sys.platform == "win32", reason="a POSIX signal death (returncode -SIGABRT / -SIGKILL)")
@pytest.mark.parametrize("mode,sig_name", [("abort", "SIGABRT"), ("kill", "SIGKILL")])
def test_file_survives_a_killed_process(tmp_path, mode, sig_name):
    sig = getattr(signal, sig_name)
    path = tmp_path / "d" / ni.FILE_NAME
    p = subprocess.run(
        [sys.executable, "-I", "-c", f"import sys; sys.path.insert(0, {str(_ROOT)!r})\n" + _CHILD, str(path), mode],
        capture_output=True, text=True, cwd=str(_ROOT), env={**os.environ, "PYTHONPATH": str(_ROOT)},
    )
    assert p.returncode == -sig, p.stderr
    pid = int(p.stdout.split()[0])
    raw = path.read_bytes()
    assert ni.report(pid, None, raw)["counts"] == {"duckdb": 1}
    assert ni.report(pid + 1, None, raw)["result"] == "other-session"


def test_next_process_keeps_the_previous_bytes_before_truncating(_data):
    path = Path(ni._path())
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(_rec(pid=4242, slots=[(0, 0), (1, 1)]))
    with ni.native_call("dns"):
        pass
    assert ni.report(4242, "b" * 36)["counts"] == {"connect": 1}
    assert ni.report(os.getpid(), None, bytes(ni._STATE["map"][:]))["result"] == "none-in-flight"


def test_report_before_any_call_reads_previous_file(_data):
    path = Path(ni._path())
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(_rec(pid=9, slots=[(2, 2)]))
    assert ni.report(9, "b" * 36)["counts"] == {"dns": 2}


def test_airplane_wraps_the_native_calls():
    src = (_ROOT / "src" / "ingest" / "airplane.py").read_text(encoding="utf-8")
    # getaddrinfo, and since R641 the four lookups that resolve in C beside it: gethostbyname(_ex), gethostbyaddr, getnameinfo (twice
    # since R645: its numeric-only path returns early)
    assert src.count('native_call("dns")') == 6
    assert src.count('native_call("connect")') == 2


def test_forensics_carries_the_field():
    src = (_ROOT / "src" / "monitoring" / "forensics.py").read_text(encoding="utf-8")
    assert 'out["native_in_flight"]' in src


def test_start_makes_the_file_so_a_session_with_no_call_still_leaves_its_own(_data):
    ni.start()
    raw = bytes(ni._STATE["map"][:])
    assert ni.report(os.getpid(), None, raw)["result"] == "no-calls-recorded"
    assert Path(ni._path()).exists()


def test_start_keeps_the_previous_process_bytes_first(_data):
    path = Path(ni._path())
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(_rec(pid=31, slots=[(0, 0), (0, 0), (1, 1)]))
    ni.start()
    assert ni.report(31, "b" * 36)["counts"] == {"lxml": 1}


def test_boot_starts_it():
    src = (_ROOT / "src" / "monitoring" / "session_hwm.py").read_text(encoding="utf-8")
    assert "_native_start()" in src


def test_a_previous_file_that_exists_but_cannot_be_read_is_unreadable_not_absent(_data, monkeypatch):
    import builtins

    ni._STATE.update({"previous": None, "captured": False})
    real = builtins.open

    def deny(path, *a, **k):
        if str(path).endswith(ni.FILE_NAME):
            raise PermissionError(13, "denied")
        return real(path, *a, **k)

    monkeypatch.setattr(builtins, "open", deny)
    ni.capture_previous_now()
    assert ni.report(7, "b")["result"] == "unreadable"


def test_stop_closes_the_map_and_no_later_call_makes_the_file_again(tmp_path):
    """Row 1034: the panic wipe stops the black box first, so its mapped file can be deleted (Windows) and never comes back."""
    ni.start()
    path = Path(ni._path())
    assert path.exists() and ni._STATE["map"] is not None
    ni.stop()
    assert ni._STATE["map"] is None
    path.unlink()  # on Windows this raises while the file is still mapped
    (tmp_path / "diagnostics").rmdir()
    with ni.native_call("dns"):
        pass
    ni.start()
    assert not (tmp_path / "diagnostics").exists()


def test_the_panic_wipe_stops_the_black_box_before_it_erases():
    from tests.js_source_helper import python_function_source

    body = python_function_source((_ROOT / "src/safety/panic.py").read_text(encoding="utf-8"), "_close_database_now")
    assert body.index("_native_stop()") < body.index("stop_jobs_and_close(0.0)")
