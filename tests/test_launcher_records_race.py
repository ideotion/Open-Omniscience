"""The launcher evidence files never lose a row to another launcher (R173).

Before: launcher_exits.jsonl, launcher_stops.jsonl and launcher_stderr.jsonl are written and trimmed by every launcher that runs. A trim was "newest N
lines to ``f.tmp``, rename over f": an append between the two steps went to the replaced file, two trims shared one temp name, and the stderr filter held
the file open for the life of the server, so a trim by another launcher sent every later row of a live one to a file nobody could read. MEASURED 17 Oct
with 8 launchers at once, the file seeded to 39 rows so the trim fires: bash exit rows 8 lost of 96, bash stop rows 69 of 96 (files left with 0 and 1
lines), PowerShell exit rows 4 of 48 with 2 torn lines; and the launcher whose server was alive lost all 3 of its stderr rows (0 of 3 in 3 of 3 rounds)
when two later launchers started and ended under it.
After: every append and every trim of one file happens under one lock for that file (flock, else a directory holding its owner's pid; a named Mutex in
PowerShell), a trim writes to a temp name of its own, the filter appends one row at a time, and a lock not obtained in time costs the TRIM, never the row.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
LAUNCH_SH = REPO / "scripts" / "launch.sh"
LAUNCH_PS1 = REPO / "scripts" / "launch_server.ps1"

posix_only = pytest.mark.skipif(sys.platform == "win32", reason="the launcher is a bash script")
_PWSH = os.environ.get("OO_PWSH") or shutil.which("pwsh")
_needs_pwsh = pytest.mark.skipif(not _PWSH or os.name == "nt", reason="no PowerShell 7 here (OO_PWSH)")

#: The longest append-plus-trim hold measured on 17 Oct under the heaviest load tried: 8 launchers at once beside 8 busy loops on 4 CPUs (bash 92.4 ms
#: over 72 holds; PowerShell 7, cold, 515.0 ms over 48; unloaded they were 27.3 ms and 144.9 ms). WHAT THE WAIT PROTECTS: the time a launcher is willing to
#: wait for the lock before it hands its row to a deferred writer (a wait below the longest hold defers more rows, and costs latency only, never a row).
MEASURED_BASH_HOLD_MS = 92.4
MEASURED_PS_HOLD_MS = 515.0
MSG = "Fatal Python error: Aborted"


def _exe(path: Path, body: str) -> None:
    path.write_text(body, encoding="utf-8")
    path.chmod(0o755)


def _server_body(mode: str) -> str:
    if mode == "exit3":
        return "exit 3\n"
    if mode == "wait":
        return 'trap \'exit 0\' TERM HUP\necho up > "$OO_TEST_PIDFILE.up"\nwhile :; do sleep 0.1; done\n'
    if mode == "abort_in_stop":  # a server that aborts (134) while it shuts down on a requested stop
        return 'trap \'exit 134\' TERM HUP\necho up > "$OO_TEST_PIDFILE.up"\nwhile :; do sleep 0.1; done\n'
    if mode == "slowerr":
        return f'echo "{MSG}" >&2\nsleep 4\necho "{MSG}" >&2\nexit 3\n'
    raise AssertionError(mode)


def _seed(path: Path, n: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps({"schema": "seed", "pid": 900000 + i}) + "\n" for i in range(n)), encoding="utf-8")


def _rows(path: Path) -> tuple[list[dict], int]:
    """(rows, torn lines): a line that is not JSON is counted and never read as a row."""
    out: list[dict] = []
    torn = 0
    for x in path.read_text(encoding="utf-8", errors="replace").splitlines() if path.exists() else []:
        if not x.strip():
            continue
        try:
            out.append(json.loads(x))
        except ValueError:
            torn += 1
    return out, torn


class _Bash:
    """Launchers over ONE data folder. Each gets a bin folder of its own: a stub rewritten under a running bash script changes what it runs."""

    def __init__(self, tmp: Path, *, no_flock: bool = False, awk: str | None = None):
        self.tmp = tmp
        self.data = tmp / "data"
        self.root = tmp / "oo"
        (self.root / "scripts").mkdir(parents=True)
        shutil.copy2(LAUNCH_SH, self.root / "scripts" / "launch.sh")
        (self.root / "pyproject.toml").write_text("[project]\nname='fake'\n", encoding="utf-8")
        (self.root / ".venv" / "bin").mkdir(parents=True)
        (self.root / ".venv" / "bin" / "activate").write_text("", encoding="utf-8")
        self.base_path = os.environ["PATH"]
        if awk:  # an awk of the named implementation first on the PATH, as the all-awk test of the filter does
            d = tmp / "awkbin"
            d.mkdir()
            _exe(d / "awk", f'#!/bin/sh\nexec "{awk}" "$@"\n')
            self.base_path = f"{d}{os.pathsep}{self.base_path}"
        if no_flock:  # every tool but flock, so the launcher takes the mkdir-lock path
            tools = tmp / "tools"
            tools.mkdir()
            for d in self.base_path.split(os.pathsep):
                if not os.path.isdir(d):
                    continue
                for n in os.listdir(d):
                    p = os.path.join(d, n)
                    if n != "flock" and not (tools / n).exists() and os.access(p, os.X_OK) and os.path.isfile(p):
                        (tools / n).symlink_to(p)
            self.base_path = str(tools)
            assert not shutil.which("flock", path=self.base_path)

    def start(self, name: str, mode: str) -> tuple[subprocess.Popen, Path]:
        mine = self.tmp / f"bin_{name}"
        mine.mkdir()
        _exe(mine / "curl", '#!/usr/bin/env bash\nf="$OO_TEST_CURLCOUNT"\nn=$(cat "$f" 2>/dev/null || echo 0)\necho $((n+1)) > "$f"\n[ "$n" -ge 1 ]\n')
        _exe(mine / "xdg-open", "#!/usr/bin/env bash\nexit 0\n")
        _exe(mine / "open-omniscience", '#!/usr/bin/env bash\necho $$ > "$OO_TEST_PIDFILE"\n' + _server_body(mode))
        env = {k: v for k, v in os.environ.items() if not k.startswith(("OO_", "XDG_DATA_HOME"))}
        env.update(PATH=f"{mine}{os.pathsep}{self.base_path}", HOME=str(self.tmp / "home"), OO_DATA_DIR=str(self.data),
                   OO_TEST_PIDFILE=str(self.tmp / f"{name}.pid"), OO_TEST_CURLCOUNT=str(self.tmp / f"{name}.curl"))
        proc = subprocess.Popen(["bash", str(self.root / "scripts" / "launch.sh")], cwd=str(self.root), env=env, stdin=subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        return proc, self.tmp / f"{name}.pid"


def _pid(path: Path, secs: float = 30) -> int:
    end = time.monotonic() + secs
    while time.monotonic() < end:
        if path.exists() and path.read_text(encoding="utf-8").strip().isdigit():
            return int(path.read_text(encoding="utf-8").strip())
        time.sleep(0.05)
    raise AssertionError(f"{path} never got a pid")


def _exits_round(tmp: Path, n: int, **kw) -> tuple[list[int], Path]:
    b = _Bash(tmp, **kw)
    f = b.data / "diagnostics" / "launcher_exits.jsonl"
    _seed(f, 39)  # one more row from each launcher and the over-40 trim fires
    procs = [b.start(f"l{i}", "exit3") for i in range(n)]
    for p, _ in procs:
        p.wait(timeout=120)
    return [_pid(pf) for _, pf in procs], f


#: WHAT THIS BOUND PROTECTS: the wait for a row that a launcher handed to its deferred writer. A launcher that cannot get the lock inside
#: ``OO_REC_LOCK_WAIT_MS`` (100) defers the row to a detached child (``OO_REC_LOCK_FOREVER=1``) that writes it AFTER the launcher has exited
#: (R174, by design), so a look taken at the launcher's exit can honestly miss a row that arrives moments later. Measured (R335, probe in
#: /mnt/project-files/audit-0.5.0/inputs/r335-launcher-race/): with the wait forced to 1 ms, 4 to 8 of 8 rows were present at exit (mkdir lock 4-7, flock 6-8) and 8 of 8
#: within 0.1 s. The bound is far above that and exists only so a row that NEVER arrives (a child that hung or died) fails the test, with the wait named.
DEFERRED_ROW_WAIT_S = 30.0


def _assert_all_present(pids: list[int], f: Path, what: str, wait_s: float = DEFERRED_ROW_WAIT_S) -> None:
    """Every launcher's row is in ``f``, none is torn, and the trim ran. Polls up to ``wait_s`` for rows still on their way from a deferred writer."""
    start = time.monotonic()
    end = start + wait_s
    while True:
        rows, torn = _rows(f)
        missing = [p for p in pids if p not in {r.get("pid") for r in rows}]
        if not missing or time.monotonic() >= end:
            break
        time.sleep(0.05)
    waited = time.monotonic() - start
    assert not missing, f"{what}: {len(missing)} of {len(pids)} rows lost ({len(rows)} lines left, {torn} torn; waited {waited:.1f} s)"
    assert not torn, f"{what}: {torn} torn lines"
    assert len(rows) <= 40, f"{what}: the trim did not run ({len(rows)} lines)"


def test_a_row_that_arrives_after_the_look_is_waited_for(tmp_path):
    """R336, red before: the helper looked once at the launcher's exit, so a row its deferred writer appended 0.4 s later failed the test."""
    import threading

    f = tmp_path / "launcher_exits.jsonl"
    _seed(f, 5)
    pids = [111, 222]
    f.write_text(f.read_text(encoding="utf-8") + json.dumps({"schema": "exit", "pid": 111}) + "\n", encoding="utf-8")

    def late() -> None:
        time.sleep(0.4)
        with open(f, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"schema": "exit", "pid": 222}) + "\n")

    t = threading.Thread(target=late, name="late-row-writer")
    t.start()
    try:
        _assert_all_present(pids, f, "late", wait_s=10)
    finally:
        t.join()


def test_a_row_that_never_arrives_still_fails_naming_the_rows_and_the_wait(tmp_path):
    f = tmp_path / "launcher_exits.jsonl"
    _seed(f, 5)
    with pytest.raises(AssertionError) as err:
        _assert_all_present([333], f, "never", wait_s=0.3)
    msg = str(err.value)
    assert "never: 1 of 1 rows lost" in msg and "waited 0." in msg, msg


@posix_only
@pytest.mark.parametrize("no_flock", [False, True], ids=["flock", "mkdir-lock"])
def test_eight_launchers_at_once_lose_no_exit_row(tmp_path, no_flock):
    for r in range(3):
        sub = tmp_path / f"r{r}"
        sub.mkdir()
        pids, f = _exits_round(sub, 8, no_flock=no_flock)
        _assert_all_present(pids, f, f"exits round {r}")


@posix_only
@pytest.mark.parametrize("no_flock", [False, True], ids=["flock", "mkdir-lock"])
def test_eight_launchers_stopped_at_once_lose_no_stop_row(tmp_path, no_flock):
    for r in range(3):
        sub = tmp_path / f"r{r}"
        sub.mkdir()
        b = _Bash(sub, no_flock=no_flock)
        f = b.data / "diagnostics" / "launcher_stops.jsonl"
        _seed(f, 39)
        procs = [b.start(f"l{i}", "wait") for i in range(8)]
        for _, pf in procs:
            end = time.monotonic() + 30
            while not Path(str(pf) + ".up").exists() and time.monotonic() < end:
                time.sleep(0.05)
            assert Path(str(pf) + ".up").exists(), "a fake server did not start"
        time.sleep(1.0)  # the launcher installs its traps right after the server starts
        pids = [_pid(pf) for _, pf in procs]
        for p, _ in procs:
            os.kill(p.pid, signal.SIGTERM)
        for p, _ in procs:
            p.wait(timeout=60)
        _assert_all_present(pids, f, f"stops round {r}")


@posix_only
@pytest.mark.parametrize("no_flock", [False, True], ids=["flock", "mkdir-lock"])
def test_a_live_launchers_stderr_rows_survive_the_trim_of_a_later_launcher(tmp_path, no_flock):
    """A's server prints an abort header, waits, prints another. B then C start and end under it (the file is over 100 lines again after B's summary, so
    C's launch-time trim fires). A's 2 line rows and its summary must all be in the file that is there at the end."""
    b = _Bash(tmp_path, no_flock=no_flock)
    f = b.data / "diagnostics" / "launcher_stderr.jsonl"
    _seed(f, 101)
    a, apid = b.start("A", "slowerr")
    time.sleep(1.5)
    for name in ("B", "C"):
        p, _ = b.start(name, "exit3")
        p.wait(timeout=60)
    a.wait(timeout=60)
    mine = _filter_rows(f, _pid(apid))
    assert sum(1 for r in mine if "line" in r) == 2 and sum(1 for r in mine if r.get("summary")) == 1, mine
    assert len(_rows(f)[0]) <= 105


# --- the lock itself: a held lock costs the TRIM and never the row; a dead owner's lock is taken over ------------------------------------------

def _helpers(tmp: Path, *, no_flock: bool) -> tuple[Path, dict[str, str]]:
    src = LAUNCH_SH.read_text(encoding="utf-8")
    block = src[src.index("OO_REC_LOCK_WAIT_MS="):src.index("# --- end of the evidence file helpers")]
    h = tmp / "helpers.sh"
    h.write_text(block, encoding="utf-8")
    env = dict(os.environ)
    if no_flock:
        b = _Bash(tmp / "tools_holder", no_flock=True)
        env["PATH"] = b.base_path
    return h, env


def _wait_for(pred, secs: float = 20) -> bool:
    end = time.monotonic() + secs
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.05)
    return pred()


def _filter_rows(f: Path, pid: int | None = None, wait_s: float = DEFERRED_ROW_WAIT_S) -> list[dict]:
    """The stderr filter's rows (of one launcher when ``pid`` is given), read once its SUMMARY row is in the file.

    The filter is a process substitution: it writes its summary row when the pipe CLOSES, after the launcher has exited (scripts/launch.sh says so
    at the filter), so a look taken at the launcher's exit can honestly miss it (field CI, 2026-11-01: ``0 == 1`` under the one-true-awk). A bounded poll
    on the row itself, never a sleep: a summary that never arrives returns what is there and the caller's assertion fails naming the rows."""
    def mine() -> list[dict]:
        return [r for r in _rows(f)[0] if pid is None or r.get("pid") == pid]

    _wait_for(lambda: any(r.get("summary") for r in mine()), wait_s)
    return mine()


@posix_only
@pytest.mark.parametrize("no_flock", [False, True], ids=["flock", "mkdir-lock"])
def test_a_row_that_times_out_is_written_under_the_lock_after_the_holder_trims_never_before(tmp_path, no_flock):
    """R174. A holder takes the lock and trims slowly (tail ... sleep ... mv). A second launcher, 0.3 s in, cannot get the lock inside its wait. On the
    R173 build it appended WITHOUT the lock, between the holder's tail and its mv, and the mv took the row away (the loaded 8-way sweep lost 15 of 240).
    Now it returns at once, having handed the row to a detached child that waits for the lock, and the row is in the file after the trim, once."""
    h, env = _helpers(tmp_path, no_flock=no_flock)
    f = tmp_path / "x.jsonl"
    _seed(f, 60)
    # The holder's trim sleeps 6 s. What is checked is the ORDER: the appender returns while the holder is still inside its trim (its temporary file is still
    # there and it has not exited). A wall-clock budget (took < 1.0 s) failed on macOS runners at 1.02 s and 1.18 s (run 44052134860) with the order right; the
    # 6 s gives a slow runner ample room, and a launcher that waited for the lock could only return after the holder's mv, so it still fails this.
    slow = (f'. "{h}"; OO_REC_LOCK_WAIT_MS=100; _slow() {{ tail -n 20 "$1" > "$1.tmp.slow"; sleep 6; mv -f "$1.tmp.slow" "$1"; }}; '
            f'oo_rec_locked "{f}" _slow "{f}"')
    trimming = tmp_path / "x.jsonl.tmp.slow"
    holder = subprocess.Popen(["bash", "-c", slow], env=env)
    try:
        assert _wait_for(trimming.exists, 30), "the holder never started its trim"
        subprocess.run(["bash", "-c", f'. "{h}"; OO_REC_LOCK_WAIT_MS=100; oo_rec_append "{f}" \'{{"pid":7}}\' 40 20'], env=env, check=True, timeout=30)
        assert trimming.exists() and holder.poll() is None, "the launcher handed the row on and went; it did not wait for the holder"
        assert {"pid": 7} not in _rows(f)[0], "nothing is written while the lock is held by someone else"
        holder.wait(timeout=30)
        assert _wait_for(lambda: {"pid": 7} in _rows(f)[0]), "the deferred row never landed"
    finally:
        holder.kill()
        holder.wait()
    time.sleep(0.5)
    rows = _rows(f)[0]
    assert sum(1 for r in rows if r == {"pid": 7}) == 1 and len(rows) == 21, "once, after the holder's trim (20 kept) and before any later trim is due"
    assert sorted(x.name for x in tmp_path.iterdir() if x.name.startswith("x.jsonl")) in (["x.jsonl", "x.jsonl.lock"], ["x.jsonl"]), "the child left no file behind"


@posix_only
def test_a_filesystem_that_cannot_lock_gets_the_row_appended_directly_not_lost(tmp_path):
    """Opus read of #1444. `flock ... || exit 99` read every flock failure as "held, try later"; the deferred child (no time bound) then failed the same way and
    wrote nothing, so on a volume that cannot lock at all (NFS without lockd, some FUSE and shared folders) the exit, stop and stderr rows vanished. A flock that
    says "cannot lock" (not its -E 99 for "held") now reaches the direct append, as a folder that cannot be written already did."""
    h, env = _helpers(tmp_path, no_flock=False)
    fake = tmp_path / "fakebin"
    fake.mkdir()
    # works on /dev/null (the probe for -E) and fails on the data file's lock descriptor, as a filesystem without lock support does
    _exe(fake / "flock", '#!/bin/sh\ncase "$*" in *"/dev/null true"*) exit 0 ;; esac\necho "flock: 9: no locks available" >&2\nexit 1\n')
    env["PATH"] = f"{fake}{os.pathsep}{env['PATH']}"
    f = tmp_path / "x.jsonl"
    _seed(f, 3)
    subprocess.run(["bash", "-c", f'. "{h}"; OO_REC_LOCK_WAIT_MS=100; oo_rec_append "{f}" \'{{"pid":9}}\' 40 20'], env=env, check=True, timeout=30)
    assert _wait_for(lambda: {"pid": 9} in _rows(f)[0]), "the row was lost on a filesystem that cannot lock"


@posix_only
def test_a_stop_whose_teardown_crashes_leaves_an_exit_row_and_a_clean_stop_does_not(tmp_path):
    """Opus read of #1444. A Ctrl-C followed by an abort (134) in the teardown left only the stop row, which the next boot reads as "a stop was asked ... Not a
    crash". The crash status is now an exit row as well; the statuses a working stop ends in (here 0) still write none."""
    results = {}
    for mode, label in (("abort_in_stop", "crash"), ("wait", "clean")):
        sub = tmp_path / label
        sub.mkdir()
        b = _Bash(sub)
        proc, pf = b.start("l0", mode)
        end = time.monotonic() + 30
        while not Path(str(pf) + ".up").exists() and time.monotonic() < end:
            time.sleep(0.05)
        assert Path(str(pf) + ".up").exists(), "the fake server did not start"
        time.sleep(1.0)  # the launcher installs its traps right after the server starts
        pid = _pid(pf)
        os.kill(proc.pid, signal.SIGTERM)
        proc.wait(timeout=60)
        results[label] = (pid, _rows(b.data / "diagnostics" / "launcher_exits.jsonl")[0], _rows(b.data / "diagnostics" / "launcher_stops.jsonl")[0])
    pid, exits, stops = results["crash"]
    assert any(r.get("pid") == pid and r.get("status") == 134 for r in exits), "a crash in a requested stop's teardown has no exit row"
    assert any(r.get("pid") == pid for r in stops), "the stop row is still written"
    pid, exits, stops = results["clean"]
    assert not any(r.get("pid") == pid for r in exits), "a stop that ended well wrote an exit row"
    assert any(r.get("pid") == pid for r in stops)


@posix_only
@pytest.mark.parametrize("no_flock", [False, True], ids=["flock", "mkdir-lock"])
def test_a_holder_that_is_stuck_for_ever_makes_the_row_late_and_a_killed_holder_releases_it(tmp_path, no_flock):
    """The ONE way a row is late (R174): the holder is alive and does not let go. The row waits with it, is not lost, and is written the moment the holder dies."""
    h, env = _helpers(tmp_path, no_flock=no_flock)
    f = tmp_path / "x.jsonl"
    _seed(f, 5)
    holder = subprocess.Popen(["bash", "-c", f'. "{h}"; oo_rec_locked "{f}" sleep 300'], env=env, start_new_session=True)
    try:
        time.sleep(0.5)
        subprocess.run(["bash", "-c", f'. "{h}"; OO_REC_LOCK_WAIT_MS=50; oo_rec_append "{f}" \'{{"pid":8}}\' 40 20'], env=env, check=True, timeout=30)
        time.sleep(1.5)
        assert {"pid": 8} not in _rows(f)[0], "late while the holder lives"
        os.killpg(holder.pid, signal.SIGKILL)  # the holder and what it was running die together, as a killed launcher does
        holder.wait()
        assert _wait_for(lambda: {"pid": 8} in _rows(f)[0], 30), "written once the holder is gone"
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(holder.pid, signal.SIGKILL)
        holder.wait()


@posix_only
def test_a_lock_whose_owner_died_is_taken_over_not_waited_on(tmp_path):
    h, env = _helpers(tmp_path, no_flock=True)
    f = tmp_path / "x.jsonl"
    _seed(f, 60)
    dead = subprocess.Popen(["true"])
    dead.wait()
    (tmp_path / "x.jsonl.lock.d").mkdir()
    (tmp_path / "x.jsonl.lock.d" / "pid").write_text(str(dead.pid), encoding="utf-8")
    subprocess.run(["bash", "-c", f'. "{h}"; oo_rec_append "{f}" \'{{"pid":2}}\' 40 20'], env=env, check=True, timeout=30)
    rows = _rows(f)[0]
    assert rows[-1] == {"pid": 2} and len(rows) == 20, "the dead owner's lock was taken over, so this append trimmed"
    assert not (tmp_path / "x.jsonl.lock.d").exists(), "and released"


@posix_only
def test_the_wait_is_not_below_what_was_measured_and_is_named_for_it():
    sh = int(re.search(r"^OO_REC_LOCK_WAIT_MS=(\d+)$", LAUNCH_SH.read_text(encoding="utf-8"), re.M).group(1))
    ps = int(re.search(r"^\$RecLockWaitMs = (\d+)$", LAUNCH_PS1.read_text(encoding="utf-8"), re.M).group(1))
    assert sh >= MEASURED_BASH_HOLD_MS and sh - MEASURED_BASH_HOLD_MS < 10, "rounded up from the measurement, not a guess"
    assert ps >= MEASURED_PS_HOLD_MS and ps - MEASURED_PS_HOLD_MS < 10
    assert "4 CPUs" in LAUNCH_SH.read_text(encoding="utf-8") and "4 CPUs" in LAUNCH_PS1.read_text(encoding="utf-8"), "the load the number was measured under is named"
    assert "WHAT THE WAIT PROTECTS" in LAUNCH_SH.read_text(encoding="utf-8")


@posix_only
def test_the_awk_filter_no_longer_holds_the_file_open():
    src = LAUNCH_SH.read_text(encoding="utf-8")
    awk = src[src.index("stderr_filter() {"):src.index("# Start the server in the background")]
    assert ">> out" in awk and "close(out)" in awk and "close(cmd)" in awk
    assert re.search(r'printf "[^\n]*>> out\n', awk) is None, "a row is never printed straight to the held file"


# --- PowerShell 7 on Linux, a fake server: the same 8-launcher run -----------------------------------------------------------------------------

#: WHAT THIS BOUND PROTECTS (item 66): a PowerShell launcher that misses the mutex hands its row to a deferred writer that is a whole new, cold pwsh
#: process, and a launcher can start two (its stderr summary row, then its exit row). On a loaded CI runner (PR #1887, run 42593941896, shard 3 beside
#: three other pytest workers) the look at 30 s after the last launcher found 25 of 26 lines, and could not say whether the eighth row was late or lost.
#: The pwsh tests no longer guess a time: they wait until every process that carries the run's token (the launchers' deferred writers inherit it) has
#: ended, THEN look once. A row missing then is LOST, whatever the load; this bound only stops a writer that never ends from hanging the suite, and its
#: message says the writers were still running, so a late row is never reported as a lost one.
WRITERS_END_WAIT_S = 240.0


def _token_env(tmp: Path) -> tuple[dict[str, str], str]:
    token = f"item66-{os.getpid()}-{time.monotonic_ns()}-{tmp.name}"
    env = {k: v for k, v in os.environ.items() if not k.startswith("OO_")}
    env["OO_TEST_WRITER_TOKEN"] = token
    return env, token


#: WHAT THIS GRACE PROTECTS (row 191): a process caught between ``exec`` and its loader filling in its argument and environment pages reads with an
#: EMPTY environment, so its token is invisible for that moment. ``Popen`` returns inside that window (the parent is let go when the old image is
#: released, before the new one's pages are set): MEASURED 20 Nov, reading a child's environment the instant ``Popen`` returned found no token in 419 of
#: 2000 spawns beside 6 busy loops on 4 CPUs, and in 201 of 500 unloaded. A look that took "no token" for "not a writer" then read a writer that had
#: just started as already ended, and failed it as LOST at 0.0 s (local suite on #2158; macOS shard 3 on #2145). A process of this user whose
#: environment reads empty or cannot be read is therefore counted as STARTING while it is younger than this, and the look waits for it; past it, an
#: empty environment is that process's own and it is no writer. The window lasts microseconds to milliseconds, so the grace costs nothing but a
#: rescan, and a process that really runs with an empty environment delays the look by this much at most.
STARTING_GRACE_S = 5.0


def _writer_scan(token: str) -> tuple[list[int], list[int]]:
    """``(alive, starting)``: the live processes that carry ``token`` in their environment (the launchers and every deferred writer they started; a
    child inherits it), and the young processes of this user whose environment cannot be read yet (see ``STARTING_GRACE_S``)."""
    import psutil

    alive, starting = [], []
    uid = os.getuid() if hasattr(os, "getuid") else None
    now = time.time()
    for proc in psutil.process_iter():
        try:
            if proc.pid == os.getpid() or proc.status() == psutil.STATUS_ZOMBIE:
                continue
            try:
                env = proc.environ()
            except (psutil.AccessDenied, psutil.ZombieProcess):  # macOS answers a process mid-exec this way (a true zombie was skipped above)
                env = None
            if env and env.get("OO_TEST_WRITER_TOKEN") == token:
                alive.append(proc.pid)
            elif not env and now - proc.create_time() < STARTING_GRACE_S and _is_own_user_process(proc, uid):
                starting.append(proc.pid)
        except (psutil.Error, OSError):
            continue
    return alive, starting


def _is_own_user_process(proc, uid: int | None) -> bool:
    """A process this user started, and not a kernel thread (which runs as root with no environment at all, and is started all the time)."""
    if uid is not None and proc.uids().real != uid:
        return False
    return not (sys.platform.startswith("linux") and (proc.pid == 2 or proc.ppid() == 2))


def _writers_alive(token: str) -> list[int]:
    """Every process the look must still wait for: the token's writers, and the processes too young to say whether they are one."""
    alive, starting = _writer_scan(token)
    return alive + starting


def _logs(tmp: Path) -> str:
    tails = []
    for e in sorted(tmp.glob("*.err")):
        t = e.read_text(encoding="utf-8", errors="replace").strip()
        if t:
            tails.append(f"{e.name}: {t[-400:]}")
    return "; ".join(tails) or "no writer said anything on stderr"


def _assert_all_present_once_writers_end(pids: list[int], f: Path, what: str, token: str, tmp: Path, wait_s: float = WRITERS_END_WAIT_S) -> None:
    """Wait for every writer of the run to END, then look once: a row missing then was lost, not late (item 66)."""
    start = time.monotonic()
    while True:
        alive, starting = _writer_scan(token)
        if not (alive or starting) or time.monotonic() - start >= wait_s:
            break
        time.sleep(0.1)
    waited = time.monotonic() - start
    rows, torn = _rows(f)
    missing = [p for p in pids if p not in {r.get("pid") for r in rows}]
    assert not (alive or starting), (f"{what}: LATE, not proven lost: {len(alive)} deferred writer(s) still running"
                                     + (f" and {len(starting)} process(es) still starting" if starting else "")
                                     + f" after {waited:.1f} s, {len(missing)} of {len(pids)} rows not in yet ({_logs(tmp)})")
    assert not missing, (f"{what}: {len(missing)} of {len(pids)} rows LOST: every writer had ended ({waited:.1f} s) and {len(rows)} lines are left, "
                         f"{torn} torn ({_logs(tmp)})")
    assert not torn, f"{what}: {torn} torn lines"
    assert len(rows) <= 40, f"{what}: the trim did not run ({len(rows)} lines)"


def test_the_writer_wait_tells_late_from_lost(tmp_path):
    """Red before (item 66): the look at a fixed 30 s could not tell a writer still running from a row that was dropped. A writer that carries the token
    holds the look until it ends; once none is left, a missing row fails as LOST, and a writer that outlives the bound fails as LATE."""
    pytest.importorskip("psutil")
    f = tmp_path / "launcher_exits.jsonl"
    _seed(f, 5)
    env, token = _token_env(tmp_path)
    w = subprocess.Popen([sys.executable, "-c", f"import json,time; time.sleep(1.5); open({str(f)!r},'a').write(json.dumps({{'pid': 444}})+'\\n')"],
                         env=env)
    try:
        _assert_all_present_once_writers_end([444], f, "late", token, tmp_path, wait_s=60)
    finally:
        w.wait()
    with pytest.raises(AssertionError, match="rows LOST: every writer had ended"):
        _assert_all_present_once_writers_end([555], f, "lost", token, tmp_path, wait_s=5)
    w = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], env=env)
    try:
        with pytest.raises(AssertionError, match="LATE, not proven lost: 1 deferred writer"):
            _assert_all_present_once_writers_end([666], f, "late", token, tmp_path, wait_s=0.5)
    finally:
        w.kill()
        w.wait()


def test_a_writer_caught_mid_exec_is_waited_for_not_read_as_ended(tmp_path, monkeypatch):
    """Row 191, red before: a process read between ``exec`` and its loader setting its pages has no environment yet (see ``STARTING_GRACE_S``), so the
    look found no token, took the writer for ended and failed a row that was on its way as LOST at 0.0 s. That window is made long here, for the one
    writer: its environment reads empty for its first 0.5 s, as a loaded runner can make it. The look now waits for it and finds its row."""
    psutil = pytest.importorskip("psutil")
    f = tmp_path / "launcher_exits.jsonl"
    _seed(f, 5)
    env, token = _token_env(tmp_path)
    w = subprocess.Popen([sys.executable, "-c", f"import json,time; time.sleep(1.0); open({str(f)!r},'a').write(json.dumps({{'pid': 777}})+'\\n')"],
                         env=env)
    real = psutil.Process.environ
    born = time.monotonic()

    def environ(self):
        if self.pid == w.pid and time.monotonic() - born < 0.5:
            return {}
        return real(self)

    monkeypatch.setattr(psutil.Process, "environ", environ)
    try:
        _assert_all_present_once_writers_end([777], f, "mid-exec", token, tmp_path, wait_s=60)
    finally:
        w.wait()


def _start_ps_launchers(tmp_path: Path, copy: Path, data: Path, env: dict[str, str], n: int) -> list[tuple[subprocess.Popen, Path]]:
    procs = []
    for i in range(n):
        server = tmp_path / f"server_{i}"
        _exe(server, "#!/usr/bin/env bash\nexit 3\n")
        marker = tmp_path / f"{i}.marker"
        with open(tmp_path / f"{i}.err", "wb") as err:  # the launcher's stderr, which its deferred writers inherit: what a writer says is read on failure
            procs.append((subprocess.Popen([_PWSH, "-NoProfile", "-File", str(copy), "-App", str(server), "-Marker", str(marker), "-DataDir", str(data)],
                                           env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=err), marker))
    return procs


@_needs_pwsh
def test_eight_powershell_launchers_lose_no_exit_row_and_tear_no_line(tmp_path):
    copy = tmp_path / "w.ps1"
    copy.write_text(LAUNCH_PS1.read_text(encoding="utf-8"), encoding="utf-8")
    data = tmp_path / "data"
    f = data / "diagnostics" / "launcher_exits.jsonl"
    _seed(f, 39)
    env, token = _token_env(tmp_path)
    procs = _start_ps_launchers(tmp_path, copy, data, env, 8)
    for p, _ in procs:
        p.wait(timeout=120)
    _assert_all_present_once_writers_end([int(m.read_text(encoding="utf-8")) for _, m in procs], f, "pwsh exits", token, tmp_path)
    assert not list((data / "diagnostics").glob("*.tmp.*")), "no temp file left behind"


@_needs_pwsh
def test_a_powershell_row_whose_deferred_writer_cannot_start_is_written_late_by_the_launcher_itself(tmp_path):
    """Item 66, red before: when no deferred writer could be started, Start-DeferredRow returned $false and the row was dropped. Now the launcher waits for
    the mutex itself, with no bound: it ends after the holder lets go, and its row is there exactly once."""
    import hashlib

    data = tmp_path / "data"
    f = data / "diagnostics" / "launcher_exits.jsonl"
    _seed(f, 5)
    name = "OOLauncherRecords-" + hashlib.sha1(str(f).lower().encode("utf-8")).hexdigest().upper()
    holder = tmp_path / "hold.ps1"
    # the holder lets go only once the launcher has started its server (its marker is written before any row) and 2 s more: a fixed sleep could end
    # before a cold launcher reached its rows, and the test would then pass on the old code without ever reaching the path it is about
    holder.write_text(f'$m = New-Object System.Threading.Mutex($false, "{name}"); [void]$m.WaitOne(); Set-Content "{tmp_path}/held" 1; '
                      f'$end = (Get-Date).AddSeconds(90); while (-not (Test-Path "{tmp_path}/m") -and (Get-Date) -lt $end) {{ Start-Sleep -Milliseconds 50 }}; '
                      f'Start-Sleep 2; Set-Content "{tmp_path}/released" 1; $m.ReleaseMutex()', encoding="utf-8")
    text = LAUNCH_PS1.read_text(encoding="utf-8").replace("$RecLockWaitMs = 520", "$RecLockWaitMs = 100")
    assert text.count("$psi.FileName = (Get-Process -Id $PID).Path") == 1
    copy = tmp_path / "w.ps1"
    copy.write_text(text.replace("$psi.FileName = (Get-Process -Id $PID).Path", '$psi.FileName = "/nonexistent/item66-no-writer"'), encoding="utf-8")
    env, token = _token_env(tmp_path)
    h = subprocess.Popen([_PWSH, "-NoProfile", "-File", str(holder)], env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        assert _wait_for(lambda: (tmp_path / "held").exists(), 30), "the holder never took the mutex"
        server = tmp_path / "server"
        _exe(server, "#!/usr/bin/env bash\nexit 3\n")
        marker = tmp_path / "m"
        subprocess.run([_PWSH, "-NoProfile", "-File", str(copy), "-App", str(server), "-Marker", str(marker), "-DataDir", str(data)], env=env,
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=120)
        assert (tmp_path / "released").exists(), "the launcher ended before the holder let go: it did not wait for the mutex"
        h.wait(timeout=30)
    finally:
        h.kill()
        h.wait()
    assert marker.exists(), "the launcher never started its server"
    pid = int(marker.read_text(encoding="utf-8"))
    assert sum(1 for r in _rows(f)[0] if r.get("pid") == pid) == 1, "the row is written once, by the launcher itself"


def test_the_ps1_text_has_the_mutex_the_replace_and_a_row_per_attempt():
    t = LAUNCH_PS1.read_text(encoding="utf-8")
    assert "if (Start-DeferredRow $Path $text $Max $Keep) { return $true }" in t, "a row no writer took is waited for, never dropped (item 66)"
    assert "if (`$m) { `$held = `$false;" not in t, "the deferred child no longer drops a row whose mutex it cannot make (item 66)"
    assert "a deferred row could not be appended" in t and "arrived cut short" in t, "what the child cannot write it says, in fixed words"
    assert "System.Threading.Mutex" in t and "[System.IO.File]::Replace(" in t and "[NullString]::Value" in t
    assert "$writable = $false" not in t, "a failed append no longer switches the later rows off"
    assert "WriteAllLines($exitRecord" not in t and "WriteAllLines($stopRecord" not in t and "WriteAllLines($stderrRecord" not in t



# --- a row written outside the lock says so (item 66 follow-up, 2026-11-14) --------------------------------------------------------------------
# Run 43552997010 (core-only shard 3, on #1967's head) left launcher_exits.jsonl with 24 lines and 7 of the 8 rows. The one trim keeps the newest 20
# and fires above 40 lines on the 39-line seed, so 24 = 20 + 4 means it read 42 lines: an append took the file to 41 WITHOUT trimming, which under
# the mutex cannot happen (every locked append trims when over 40). So a writer went around the mutex, or a trim threw and was swallowed, and a row
# was lost. Every one of those paths was silent, so the red could not say which ran. Each now writes one line in fixed words on stderr, which
# _logs() puts in the race tests' failure message; the cause itself is NOT yet isolated (no PowerShell where it was looked at).

_UNLOCKED_SAID = "launcher record: a row was appended without the lock: "
_NOT_WRITTEN_SAID = "launcher record: a row could not be appended after 5 tries and was not written"


def test_every_write_around_the_lock_and_every_failed_trim_is_said():
    from tests.js_source_helper import ps_function_body

    t = LAUNCH_PS1.read_text(encoding="utf-8")
    body = ps_function_body(t, "Add-RowTrimmed")
    assert "return (Add-RowText" not in body, "Add-RowTrimmed appends outside the lock only through Add-RowUnlocked, which says so"
    assert body.count("Add-RowUnlocked $Path $text") == 4, "the four ways around the lock: no mutex, a wait that threw (twice), a fallback wait run out"
    assert _NOT_WRITTEN_SAID in body, "a row the launcher could not append is said, not dropped in silence"
    unlocked = ps_function_body(t, "Add-RowUnlocked")
    assert _UNLOCKED_SAID.rstrip(": ") in unlocked and _NOT_WRITTEN_SAID in unlocked
    trim = ps_function_body(t, "Limit-Rows")
    assert "} catch { }\n    if (Test-Path -LiteralPath $tmp)" not in trim and "a trim failed and the file was left as it was" in trim
    assert "a deferred row was appended without the lock: no lock could be made" in t
    assert "a deferred row was appended without the lock: waiting for its lock failed" in t
    assert "catch [System.Threading.AbandonedMutexException] { `$held = `$true } catch { } }" not in t, "the deferred child's wait no longer fails in silence"


# --- a mutex that cannot be made at the first try is tried again, and a failure names its exception type (docket row 772 (b), 2026-12-03) --------
# Seen twice on 3 Dec on Linux (core-only shard 3, PowerShell 7): 1 of 8 rows lost, 25 lines left (the 20 a trim kept and 5 later rows), and one
# launcher said "no lock could be made for the file". Get-RecMutex gave up at the first exception and dropped it, so the red could not say what
# was thrown. On Linux .NET keeps a named mutex in a file under a shared temporary folder, and its runtime has a recorded race between two
# processes that create the same name at once (dotnet/runtime issue 91987: the loser gets an IOException; fixed for .NET 11 on 30 June 2026).
# NOT SHOWN HERE that this is what the launcher met: the exception was never recorded. The type name it now writes is what will say.

_MUTEX_MADE = "return New-Object System.Threading.Mutex($false, $name)"
_NO_LOCK_SAID = "no lock could be made for the file"


def test_a_mutex_that_cannot_be_made_is_tried_again_a_bounded_number_of_times():
    """Red before: one try, and the first exception sent the row around the lock."""
    from tests.js_source_helper import ps_function_body

    t = LAUNCH_PS1.read_text(encoding="utf-8")
    body = ps_function_body(t, "Get-RecMutex")
    assert body.count(_MUTEX_MADE) == 1, "one place makes the mutex (the pwsh tests replace that line)"
    loop = re.search(r"for \(\$try = 1; \$try -le (\d+); \$try\+\+\) \{", body)
    assert loop, "the mutex is made in a counted loop, never an open one"
    tries = int(loop.group(1))
    pause = re.search(r"if \(\$try -lt (\d+)\) \{ Start-Sleep -Milliseconds \((\d+) \* \$try\) \}", body)
    assert pause and int(pause.group(1)) == tries, "a short sleep between the tries, none after the last"
    assert body.index(loop.group(0)) < body.index(_MUTEX_MADE) < body.index(pause.group(0)), "the sleep follows a failed try inside the loop"
    longest_ms = int(pause.group(2)) * sum(range(1, tries))
    ps_wait = int(re.search(r"^\$RecLockWaitMs = (\d+)$", t, re.M).group(1))
    # WHAT THIS BOUND PROTECTS: a launcher that can never make its mutex stops draining the server's stderr for this long at each row it keeps. It
    # stays below the time the launcher already waits for a mutex somebody else holds, so the retry adds no longer stall than the lock itself.
    assert 2 <= tries <= 10 and 0 < longest_ms <= ps_wait, f"{tries} tries, {longest_ms} ms of sleep at most, against a lock wait of {ps_wait} ms"
    assert body.rstrip().endswith("return $null\n}"), "after the last try the caller is told there is no mutex, as before"


def test_a_mutex_that_cannot_be_made_says_the_exception_type_and_nothing_else():
    """Red before: `catch { return $null }` dropped the exception, so "no lock could be made" could not say why."""
    from tests.js_source_helper import ps_function_body

    t = LAUNCH_PS1.read_text(encoding="utf-8")
    body = ps_function_body(t, "Get-RecMutex")
    assert '$script:RecMutexFailed = " (" + $_.Exception.GetBaseException().GetType().Name + ")"' in body, "the type name of the innermost exception"
    assert body.count("$_") == 1, "nothing else of the exception is read: its message can carry the mutex name or a path"
    assert body.index('$script:RecMutexFailed = ""') < body.index("for ("), "a mutex made at once leaves no reason from an earlier row"
    # The deferred child is handed this function as text and has only $Utf8 beside it: a launcher variable used here would be empty there.
    assert '@("Add-RowText", "Get-RecMutex", "Limit-Rows")' in t, "the deferred child makes its mutex with the same function"
    names = set(re.findall(r"\$(?:script:)?[A-Za-z_]\w*", body))
    assert names <= {"$Path", "$try", "$sha", "$name", "$false", "$null", "$_", "$script:RecMutexFailed"}, sorted(names)
    said = '"' + _NO_LOCK_SAID + '" + $script:RecMutexFailed'
    assert ps_function_body(t, "Add-RowTrimmed").count(said) == 1, "the launcher adds the type name to the words it already said"
    child = "a deferred row was appended without the lock: " + _NO_LOCK_SAID + "' + `$script:RecMutexFailed"
    assert ps_function_body(t, "Start-DeferredRow").count(child) == 1, "and so does the deferred child"


@_needs_pwsh
def test_a_mutex_made_at_the_third_try_puts_the_row_under_the_lock(tmp_path):
    """Red before: the first exception sent the row around the lock. Two tries fail here, the third makes the mutex: nothing is said and the row is there."""
    pytest.importorskip("psutil")
    t = LAUNCH_PS1.read_text(encoding="utf-8")
    assert t.count(_MUTEX_MADE) == 1
    twice = 'if ($try -lt 3) { throw (New-Object System.IO.IOException "row772-not-to-be-printed") }; ' + _MUTEX_MADE
    f, pid, err = _one_ps_launcher(tmp_path, t.replace(_MUTEX_MADE, twice))
    assert sum(1 for r in _rows(f)[0] if r.get("pid") == pid) == 1, f"the row is written once ({err[-400:]})"
    assert "without the lock" not in err and "row772" not in err, err[-400:]


@_needs_pwsh
def test_a_mutex_that_can_never_be_made_names_the_exception_type_and_not_its_message(tmp_path):
    pytest.importorskip("psutil")
    t = LAUNCH_PS1.read_text(encoding="utf-8")
    assert t.count(_MUTEX_MADE) == 1
    f, pid, err = _one_ps_launcher(tmp_path, t.replace(_MUTEX_MADE, 'throw (New-Object System.IO.IOException "row772-not-to-be-printed")'))
    assert sum(1 for r in _rows(f)[0] if r.get("pid") == pid) == 1, f"the row is still written, once ({err[-400:]})"
    assert _UNLOCKED_SAID + _NO_LOCK_SAID + " (IOException)" in err, err[-400:]
    assert "row772" not in err, "the exception's message is never printed"


def _one_ps_launcher(tmp_path: Path, text: str) -> tuple[Path, int, str]:
    copy = tmp_path / "w.ps1"
    copy.write_text(text, encoding="utf-8")
    data = tmp_path / "data"
    (data / "diagnostics").mkdir(parents=True)
    env, token = _token_env(tmp_path)
    [(p, marker)] = _start_ps_launchers(tmp_path, copy, data, env, 1)
    p.wait(timeout=120)
    end = time.monotonic() + WRITERS_END_WAIT_S
    while _writers_alive(token) and time.monotonic() < end:
        time.sleep(0.1)
    return data / "diagnostics" / "launcher_exits.jsonl", int(marker.read_text(encoding="utf-8")), (tmp_path / "0.err").read_text(encoding="utf-8", errors="replace")


@_needs_pwsh
def test_a_row_appended_without_the_lock_is_written_and_said(tmp_path):
    """Red before: with no mutex to be had, the row was appended and nothing said the lock had been skipped."""
    pytest.importorskip("psutil")
    t = LAUNCH_PS1.read_text(encoding="utf-8")
    made = "return New-Object System.Threading.Mutex($false, $name)"
    assert t.count(made) == 1
    f, pid, err = _one_ps_launcher(tmp_path, t.replace(made, "return $null"))
    assert sum(1 for r in _rows(f)[0] if r.get("pid") == pid) == 1, f"the row is still written, once ({err[-400:]})"
    assert _UNLOCKED_SAID + "no lock could be made for the file" in err, err[-400:]


@_needs_pwsh
def test_a_row_that_cannot_be_appended_is_said_not_dropped_in_silence(tmp_path):
    """Red before: a launcher whose append failed five times returned $false to a [void] and its exit row was gone without a word."""
    pytest.importorskip("psutil")
    data = tmp_path / "data"
    (data / "diagnostics" / "launcher_exits.jsonl").mkdir(parents=True)  # a directory where the file goes: every append fails
    copy = tmp_path / "w.ps1"
    copy.write_text(LAUNCH_PS1.read_text(encoding="utf-8"), encoding="utf-8")
    env, token = _token_env(tmp_path)
    [(p, _)] = _start_ps_launchers(tmp_path, copy, data, env, 1)
    p.wait(timeout=120)
    err = (tmp_path / "0.err").read_text(encoding="utf-8", errors="replace")
    assert _NOT_WRITTEN_SAID in err, err[-400:]


# --- what the change leaves behind, and what keeps it from going back (R173 confirmations) -------------------------------------------------

@posix_only
def test_the_rows_are_the_bytes_they_were_before_the_lock(tmp_path):
    """No new field and no new byte: the exact shape of every row, with the time and the pids blanked."""
    b = _Bash(tmp_path)
    p, _ = b.start("a", "slowerr")
    p.wait(timeout=60)
    q, qpf = b.start("w", "wait")
    end = time.monotonic() + 20
    while not Path(str(qpf) + ".up").exists() and time.monotonic() < end:
        time.sleep(0.05)
    time.sleep(0.8)
    os.kill(q.pid, signal.SIGTERM)
    q.wait(timeout=60)
    # The stderr filter is a process substitution: it writes its summary row when the pipe CLOSES, after the launcher itself has exited (scripts/launch.sh
    # says so at the filter). The loaded full-suite run of 17 Oct read the file before the last launch's summary row (kept_lines 0) was written and saw
    # every other row; so the read waits for the two summary rows this test starts, up to the same 20 s the test gives the server to come up.
    stderr_rows = b.data / "diagnostics" / "launcher_stderr.jsonl"
    end = time.monotonic() + 20
    while time.monotonic() < end:
        if stderr_rows.exists() and stderr_rows.read_text(encoding="utf-8").count('"summary":true') >= 2:
            break
        time.sleep(0.05)

    def shape(name):
        # boot_id is null where the system keeps no boot id (macOS has no /proc): the field is there either way, which is what this pins
        return re.sub(r'"(at|started_at)":"[^"]*"|"pid":\d+|"boot_id":(?:"[^"]*"|null)', lambda m: m.group(0).split(":")[0] + ":X", (b.data / "diagnostics" / name).read_text(encoding="utf-8"))

    assert shape("launcher_exits.jsonl") == '{"schema":"oo-launcher-exit-1","at":X,"started_at":X,"pid":X,"boot_id":X,"status":3,"signal":null}\n'
    assert shape("launcher_stops.jsonl") == '{"schema":"oo-launcher-stop-1","at":X,"pid":X,"boot_id":X,"signal":"SIGTERM"}\n'
    line = '{"schema":"oo-launcher-stderr-1","at":X,"pid":X,"boot_id":X,"line":"' + MSG + '"}\n'
    assert shape("launcher_stderr.jsonl") == line + line + ('{"schema":"oo-launcher-stderr-1","at":X,"pid":X,"boot_id":X,"summary":true,"kept_lines":2,"dropped_lines":0,"over_cap_lines":0}\n'
                                                      + '{"schema":"oo-launcher-stderr-1","at":X,"pid":X,"boot_id":X,"summary":true,"kept_lines":0,"dropped_lines":0,"over_cap_lines":0}\n')


@posix_only
@pytest.mark.skipif(shutil.which("flock") is None, reason="no flock(1) here (macOS ships none): the launcher takes the mkdir lock, pinned by test_the_mkdir_lock_leaves_nothing_after_a_normal_exit")
def test_after_a_normal_exit_only_the_empty_flock_files_are_left(tmp_path):
    pids, f = _exits_round(tmp_path, 3)
    left = sorted(x.name for x in f.parent.iterdir())
    assert left == ["launcher_exits.jsonl", "launcher_exits.jsonl.lock", "launcher_stderr.jsonl", "launcher_stderr.jsonl.lock"], left
    assert all(x.stat().st_size == 0 for x in f.parent.glob("*.lock")), "the lock files hold no bytes"


@posix_only
def test_the_mkdir_lock_leaves_nothing_after_a_normal_exit(tmp_path):
    pids, f = _exits_round(tmp_path, 3, no_flock=True)
    want = ["launcher_exits.jsonl", "launcher_stderr.jsonl"]
    # CI evidence (#1504, 26 Oct): the one leftover was `.launcher_stderr.<pid>.pid`, the filter's own pid file, which its END removes after the summary row.
    # WHAT THE WAIT PROTECTS: the launchers have exited, but two writers outlive them by design and hold the lock while they finish: the stderr
    # filter writes its summary row after the launcher returns (measured 0 to 55 ms under load, scripts/launcher_stderr_exposure.py), and a launcher
    # that missed the lock handed its row to a detached child (R174). A single look right after the wait caught that lock in use (main red 9). The
    # lock must be GONE once they are done, so poll until the folder is the two files or the wait ends; a lock that never goes still fails.
    end = time.monotonic() + 30
    stderr_rec = f.parent / "launcher_stderr.jsonl"

    def settled() -> bool:
        # every writer has finished only when all three exit rows AND all three summary rows are on disk (a deferred child's row is one of them),
        # so a 50 ms look cannot land in the gap between one writer's lock and the next one's
        exits = {r.get("pid") for r in _rows(f)[0]}
        summaries = sum(1 for r in _rows(stderr_rec)[0] if r.get("summary"))
        return all(p in exits for p in pids) and summaries == len(pids)

    names = sorted(x.name for x in f.parent.iterdir())
    while (names != want or not settled()) and time.monotonic() < end:
        time.sleep(0.05)
        names = sorted(x.name for x in f.parent.iterdir())
    assert settled(), "a launcher's row or a filter's summary never arrived"
    assert names == want, "the rows' files and nothing of the lock"


@posix_only
def test_a_killed_holder_leaves_its_lock_directory_and_the_next_append_takes_it_over_and_removes_it(tmp_path):
    h, env = _helpers(tmp_path, no_flock=True)
    f = tmp_path / "x.jsonl"
    f.write_text("", encoding="utf-8")
    # the holder is killed with SIGKILL while it holds the lock (it kills the shell that took the lock)
    subprocess.run(["bash", "-c", f'. "{h}"; oo_rec_locked "{f}" bash -c \'kill -9 $PPID\''], env=env, timeout=30)
    d = tmp_path / "x.jsonl.lock.d"
    assert d.is_dir() and [x.name for x in d.iterdir()] == ["pid"], "the stale lock stays until the next launcher"
    assert (d / "pid").stat().st_size <= 8, "a pid and a newline: the only bytes a killed holder can leave"
    subprocess.run(["bash", "-c", f'. "{h}"; oo_rec_append "{f}" \'{{"pid":3}}\' 40 20'], env=env, check=True, timeout=30)
    assert not d.exists() and sorted(x.name for x in tmp_path.iterdir() if x.name.startswith("x.")) == ["x.jsonl"]
    assert _rows(f)[0] == [{"pid": 3}]


@posix_only
def test_a_temp_file_left_by_a_killed_trim_is_removed_by_the_next_trim_and_a_live_ones_is_not(tmp_path):
    h, env = _helpers(tmp_path, no_flock=False)
    f = tmp_path / "x.jsonl"
    _seed(f, 60)
    dead = subprocess.Popen(["true"])
    dead.wait()
    live = subprocess.Popen(["sleep", "30"])
    try:
        (tmp_path / f"x.jsonl.tmp.{dead.pid}").write_text("x" * 100, encoding="utf-8")
        (tmp_path / f"x.jsonl.tmp.{live.pid}").write_text("y", encoding="utf-8")
        subprocess.run(["bash", "-c", f'. "{h}"; oo_rec_append "{f}" \'{{"pid":4}}\' 40 20'], env=env, check=True, timeout=30)
        names = sorted(x.name for x in tmp_path.iterdir() if x.name.startswith("x.jsonl.tmp"))
    finally:
        live.kill()
        live.wait()
    assert names == [f"x.jsonl.tmp.{live.pid}"], names


@posix_only
def test_the_filter_is_handed_the_helper_source_not_exported_functions():
    """Pin for the eval path: an exported bash function did not reach the shell the one-true-awk starts, and every row was lost with a close status of 0."""
    src = LAUNCH_SH.read_text(encoding="utf-8")
    assert "export -f" not in src, "a function in the environment is also copied into the server's environment"
    assert 'eval \\"$OO_REC_LIB\\"' in src and 'OO_REC_LIB="$(oo_rec_lib)"' in src


@posix_only
@pytest.mark.skipif(not shutil.which("original-awk"), reason="no one-true-awk here")
def test_the_filter_records_under_the_one_true_awk(tmp_path):
    b = _Bash(tmp_path, awk=shutil.which("original-awk"))
    f = b.data / "diagnostics" / "launcher_stderr.jsonl"
    p, pf = b.start("A", "slowerr")
    p.wait(timeout=60)
    mine = _filter_rows(f)
    assert sum(1 for r in mine if "line" in r) == 2 and sum(1 for r in mine if r.get("summary")) == 1, mine


@_needs_pwsh
def test_a_powershell_trim_removes_the_temp_file_of_a_dead_launcher_and_keeps_a_live_ones(tmp_path):
    copy = tmp_path / "w.ps1"
    copy.write_text(LAUNCH_PS1.read_text(encoding="utf-8"), encoding="utf-8")
    data = tmp_path / "data"
    f = data / "diagnostics" / "launcher_exits.jsonl"
    _seed(f, 45)
    dead = subprocess.Popen(["true"])
    dead.wait()
    live = subprocess.Popen(["sleep", "30"])
    try:
        (f.parent / f"launcher_exits.jsonl.tmp.{dead.pid}").write_text("x" * 50, encoding="utf-8")
        (f.parent / f"launcher_exits.jsonl.tmp.{live.pid}").write_text("y", encoding="utf-8")
        server = tmp_path / "server"
        _exe(server, "#!/usr/bin/env bash\nexit 3\n")
        env = {k: v for k, v in os.environ.items() if not k.startswith("OO_")}
        subprocess.run([_PWSH, "-NoProfile", "-File", str(copy), "-App", str(server), "-DataDir", str(data)], env=env, stdin=subprocess.DEVNULL,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=120)
        names = sorted(x.name for x in f.parent.glob("launcher_exits.jsonl.tmp.*"))
    finally:
        live.kill()
        live.wait()
    assert names == [f"launcher_exits.jsonl.tmp.{live.pid}"], names


def test_the_reader_orders_stderr_lines_by_the_rows_own_time_not_by_their_place_in_the_file(tmp_path, monkeypatch):
    """R174: a row handed on by a launcher that could not get the lock lands after later rows. The lines shown are in the order they were printed."""
    from src.monitoring import exit_evidence as ee

    monkeypatch.setenv("OO_DATA_DIR", str(tmp_path))
    d = tmp_path / "diagnostics"
    d.mkdir()
    rows = [{"schema": "oo-launcher-stderr-1", "at": at, "pid": 4242, "boot_id": None, "line": line}
            for at, line in (("2026-10-17T10:00:03Z", "free(): invalid pointer"), ("2026-10-17T10:00:01Z", "Fatal Python error: Aborted"),
                             ("2026-10-17T10:00:02Z", "free(): invalid size"))]
    (d / ee.LAUNCHER_STDERR).write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    got = ee.launcher_stderr(4242, None, "2026-10-17T09:00:00Z")
    assert ee.STDERR_LINES_SHOWN == 2
    assert got["lines"] == ["free(): invalid size", "free(): invalid pointer"], "the newest two by the rows' own time, oldest first (file order would show 'Fatal ...' and 'invalid size')"


@_needs_pwsh
def test_a_powershell_row_that_times_out_is_written_by_a_detached_child_under_the_mutex_after_the_holder_lets_go(tmp_path):
    import hashlib

    data = tmp_path / "data"
    f = data / "diagnostics" / "launcher_exits.jsonl"
    _seed(f, 5)
    name = "OOLauncherRecords-" + hashlib.sha1(str(f).lower().encode("utf-8")).hexdigest().upper()
    holder = tmp_path / "hold.ps1"
    holder.write_text(f'$m = New-Object System.Threading.Mutex($false, "{name}"); [void]$m.WaitOne(); Set-Content "{tmp_path}/held" 1; Start-Sleep 4; $m.ReleaseMutex()',
                      encoding="utf-8")
    copy = tmp_path / "w.ps1"
    copy.write_text(LAUNCH_PS1.read_text(encoding="utf-8").replace("$RecLockWaitMs = 520", "$RecLockWaitMs = 100"), encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if not k.startswith("OO_")}
    h = subprocess.Popen([_PWSH, "-NoProfile", "-File", str(holder)], env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        assert _wait_for(lambda: (tmp_path / "held").exists(), 30), "the holder never took the mutex"
        server = tmp_path / "server"
        _exe(server, "#!/usr/bin/env bash\nexit 3\n")
        marker = tmp_path / "m"
        subprocess.run([_PWSH, "-NoProfile", "-File", str(copy), "-App", str(server), "-Marker", str(marker), "-DataDir", str(data)], env=env,
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60)
        pid = int(marker.read_text(encoding="utf-8"))
        assert pid not in {r.get("pid") for r in _rows(f)[0]}, "nothing is written while the mutex is held by someone else"
        h.wait(timeout=30)
        assert _wait_for(lambda: pid in {r.get("pid") for r in _rows(f)[0]}, 60), "the deferred row never landed"
    finally:
        h.kill()
        h.wait()
    time.sleep(1.0)
    assert sum(1 for r in _rows(f)[0] if r.get("pid") == pid) == 1
    assert sorted(x.name for x in f.parent.iterdir()) == ["launcher_exits.jsonl", "launcher_stderr.jsonl"], "the child left no file behind"


def pid_in_rows(f: Path, pid: str) -> bool:
    return int(pid) in {r.get("pid") for r in _rows(f)[0]}


def _all_cmdlines() -> list[str]:
    out = []
    for d in Path("/proc").iterdir():
        if d.name.isdigit():
            try:
                out.append((d / "cmdline").read_bytes().replace(b"\0", b" ").decode("utf-8", errors="replace"))
            except OSError:
                continue
    return out


@posix_only
@pytest.mark.parametrize("no_flock", [False, True], ids=["flock", "mkdir-lock"])
def test_a_deferred_bash_row_is_never_in_any_command_line(tmp_path, no_flock):
    """R174 / the passphrase rule: a command line is visible to every local user. The row of a launcher that deferred it stays in the memory of the
    detached subshell. The marker is assembled at run time so it is not in the text of the caller's own script either."""
    if not Path("/proc/self/cmdline").exists():
        pytest.skip("no /proc")
    h, env = _helpers(tmp_path, no_flock=no_flock)
    f = tmp_path / "x.jsonl"
    _seed(f, 5)
    marker = "SECRET-ROW-MARKER-31415"
    holder = subprocess.Popen(["bash", "-c", f'. "{h}"; oo_rec_locked "{f}" sleep 8'], env=env, start_new_session=True)
    try:
        time.sleep(0.5)
        subprocess.run(["bash", "-c", f'. "{h}"; OO_REC_LOCK_WAIT_MS=50; m="$(printf %s {marker[::-1]} | rev)"; oo_rec_append "{f}" "{{\\"m\\":\\"$m\\"}}" 40 20'],
                       env=env, check=True, timeout=30)
        time.sleep(0.5)  # the detached subshell is waiting for the lock now
        seen = [c for c in _all_cmdlines() if marker in c and "shell-snapshots" not in c and "pytest" not in c]  # not the shell that runs this very test
        assert seen == [], f"the row is in a command line: {seen[:1]}"
        os.killpg(holder.pid, signal.SIGKILL)
        holder.wait()
        assert _wait_for(lambda: any(r.get("m") == marker for r in _rows(f)[0]), 30), "and it still lands"
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(holder.pid, signal.SIGKILL)
        holder.wait()


@_needs_pwsh
def test_a_deferred_powershell_row_is_never_in_the_childs_command_line(tmp_path):
    """The child's command line is ONE fixed script: two rows with different pids, times and folders give the identical decoded script, and it holds none of
    the row's fields or the folder. The row travels through the child's standard input."""
    import base64
    import hashlib

    if not Path("/proc/self/cmdline").exists():
        pytest.skip("no /proc")
    scripts = []
    for n in range(2):
        sub = tmp_path / f"run{n}"
        sub.mkdir()
        data = sub / "data"
        f = data / "diagnostics" / "launcher_exits.jsonl"
        _seed(f, 5)
        name = "OOLauncherRecords-" + hashlib.sha1(str(f).lower().encode("utf-8")).hexdigest().upper()
        holder = sub / "hold.ps1"
        holder.write_text(f'$m = New-Object System.Threading.Mutex($false, "{name}"); [void]$m.WaitOne(); Set-Content "{sub}/held" 1; Start-Sleep 12; $m.ReleaseMutex()',
                          encoding="utf-8")
        copy = sub / "w.ps1"
        copy.write_text(LAUNCH_PS1.read_text(encoding="utf-8").replace("$RecLockWaitMs = 520", "$RecLockWaitMs = 100"), encoding="utf-8")
        env = {k: v for k, v in os.environ.items() if not k.startswith("OO_")}
        h = subprocess.Popen([_PWSH, "-NoProfile", "-File", str(holder)], env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            assert _wait_for(lambda sub=sub: (sub / "held").exists(), 30)
            server = sub / "server"
            _exe(server, f"#!/usr/bin/env bash\nsleep 0.{n + 2}\nexit 3\n")
            marker = sub / "m"
            subprocess.run([_PWSH, "-NoProfile", "-File", str(copy), "-App", str(server), "-Marker", str(marker), "-DataDir", str(data)], env=env,
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60)
            pid = marker.read_text(encoding="utf-8").strip()
            time.sleep(0.5)
            enc = [c for c in _all_cmdlines() if "-EncodedCommand " in c and "hold.ps1" not in c]
            assert enc, "the deferred child is not running"
            for c in enc:
                script = base64.b64decode(c.split("-EncodedCommand ", 1)[1].split()[0]).decode("utf-16-le")
                assert "oo-launcher" not in script and str(sub) not in script and f'"pid":{pid}' not in script and "exits.jsonl" not in script, "a field of the row or the path is in the command line"
                scripts.append(script)
        finally:
            h.kill()
            h.wait()
        # let the deferred child finish before the next run: the mutex is gone with the holder
        _wait_for(lambda f=f, pid=pid: pid_in_rows(f, pid), 60)
    assert len(set(scripts)) == 1, "the command line is the same fixed script whatever the row is"




@posix_only
@pytest.mark.skipif(not Path("/proc/self/stat").exists(), reason="the holder's own pid is read from /proc here; macOS has none")
def test_the_mkdir_lock_records_the_pid_of_the_shell_holding_it_without_bashpid(tmp_path):
    """macOS ships bash 3.2, which has no BASHPID: `${BASHPID:-$$}` then recorded the LAUNCHER's pid for a lock held by its deferred child, so a second launcher
    saw the launcher exit and took a lock over that the child still held. The recorded pid is the holder's own, with and without BASHPID."""
    h, env = _helpers(tmp_path, no_flock=True)
    f = tmp_path / "x.jsonl"
    _seed(f, 3)
    show = (f'. "{h}"; _show() {{ read -r mine _ < /proc/self/stat; printf "%s %s\\n" "$mine" "$(cat "{f}.lock.d/pid")"; }}; '
            f'unset BASHPID; ( oo_rec_locked "{f}" _show ) ; ( BASHPID=; unset BASHPID; oo_rec_locked "{f}" _show )')
    out = subprocess.run(["bash", "-c", show], env=env, capture_output=True, text=True, check=True, timeout=30).stdout.split("\n")
    for line in [x for x in out if x]:
        mine, recorded = line.split()
        assert mine == recorded, f"the lock names pid {recorded}, held by {mine}"


@posix_only
def test_a_takeover_does_not_carry_off_a_lock_a_live_launcher_made_between_the_read_and_the_move(tmp_path):
    """The takeover race of the mkdir lock: launcher A reads a dead owner, the lock is released and made again by a LIVE launcher B. The interleaving is forced by
    an `ln` that hands the lock to B just before A links its reap mark into it. A reads B under the mark, leaves B's lock where it is (it is never moved, so it is
    never absent while B holds it: row 100, the old move-and-put-back left it free for an instant and two launchers held it), runs nothing, and defers its row."""
    h, env = _helpers(tmp_path, no_flock=True)
    f = tmp_path / "x.jsonl"
    _seed(f, 3)
    dead = subprocess.Popen(["true"])
    dead.wait()
    lock = tmp_path / "x.jsonl.lock.d"
    lock.mkdir()
    (lock / "pid").write_text(str(dead.pid), encoding="utf-8")
    live = subprocess.Popen(["sleep", "120"])
    try:
        script = (f'. "{h}"; OO_REC_LOCK_WAIT_MS=50; ln() {{ case "$2" in */reap) printf "%s\\n" {live.pid} > "{lock}/pid" ;; esac; command ln "$@"; }}; '
                  f'mv() {{ case "$1" in *.lock.d) echo "moved $1" >> "{tmp_path}/moves" ;; esac; command mv "$@"; }}; '
                  f'oo_rec_append "{f}" \'{{"pid":5}}\' 0 0')
        subprocess.run(["bash", "-c", script], env=env, check=True, timeout=30)
        assert lock.is_dir() and (lock / "pid").read_text(encoding="utf-8").strip() == str(live.pid), "the live launcher's lock stays where it is"
        assert not (tmp_path / "moves").exists(), "a lock somebody may hold is never moved"
        assert not (lock / "reap").exists(), "the taker's mark is gone"
        assert {"pid": 5} not in _rows(f)[0], "and nothing was written under it"
    finally:
        live.kill()
        live.wait()
    assert _wait_for(lambda: {"pid": 5} in _rows(f)[0], 30), "the deferred row lands once the live holder is gone"


@posix_only
@pytest.mark.parametrize("case", ["empty", "remade"])
def test_a_takeover_puts_back_a_lock_whose_owner_has_not_written_its_pid_yet_and_never_nests_it(tmp_path, case):
    """Opus read: a live launcher that has made the lock directory and not yet written its pid reads as an empty owner; the takeover that moved it used to delete it.
    And a lock made again while the moved one is held must not have the moved one nested inside it."""
    h, env = _helpers(tmp_path, no_flock=True)
    f = tmp_path / f"{case}.jsonl"
    _seed(f, 3)
    lock = tmp_path / f"{case}.jsonl.lock.d"
    dead = subprocess.Popen(["true"])
    dead.wait()
    lock.mkdir()
    (lock / "pid").write_text(str(dead.pid), encoding="utf-8")
    shadow = (f': > "{lock}/pid"' if case == "empty" else f'command mv "{lock}" "{lock}.stash"; command mkdir "{lock}"; sleep 100 & printf "%s\\n" $! > "{lock}/pid"')
    # The shadow runs ONCE (mkdir is atomic): the deferred child is forked from this shell and inherits the `mv` function, so a shadow that fired on every
    # call would, in the child, put a new live lock back between the test's removal of the old one and the child's own takeover, and the row would wait for
    # the stand-in's 100 s (CI, 2026-10-26: two `sleep` orphans where the test starts one).
    script = (f'. "{h}"; OO_REC_LOCK_WAIT_MS=50; ln() {{ case "$2" in */reap) if command mkdir "{tmp_path}/{case}.shadow" 2>/dev/null; then {shadow}; fi ;; esac; '
              f'command ln "$@"; }}; oo_rec_append "{f}" \'{{"pid":6}}\' 0 0')
    subprocess.run(["bash", "-c", script], env=env, check=True, timeout=30)
    try:
        assert lock.is_dir(), "the lock a launcher made in between is still there"
        assert not list(lock.glob("*.dead.*")), "the moved lock was not nested inside it"
        assert not list(tmp_path.glob(f"{case}.jsonl.lock.d.dead.*")), "and none was left behind"
        assert not (lock / "reap").exists(), "the taker's mark is gone"
        assert {"pid": 6} not in _rows(f)[0], "nothing was written under a lock somebody else holds"
    finally:
        # The stand-in's lock is released the way the launcher releases one: renamed away in ONE step, and only then is its holder killed and the renamed
        # copy removed. Row 171 (macOS, 4 workers, 18 Nov): the test killed the holder FIRST and then ran rm -rf on the lock in place. The deferred child
        # polls every 10 ms and takes a dead owner's lock over, so it could start a takeover inside the lock while rm -rf was walking it: rm unlinked the
        # pid file, the child read no owner under its mark and gave up, and rm's rmdir met the child's temp mark ("Directory not empty"). That leaves a
        # lock directory with no pid file, which nobody takes over (an empty owner is a launcher that has not written its pid yet), so the row waited
        # for ever. A rename cannot be half done, so the child sees the old lock or no lock, never a lock being taken apart.
        gone = tmp_path / f"{case}.released"
        with contextlib.suppress(FileNotFoundError):
            os.rename(lock, gone)
        pidfile = gone / "pid"
        held = pidfile.read_text(encoding="utf-8").strip() if pidfile.exists() else ""
        if held.isdigit():
            with contextlib.suppress(ProcessLookupError):
                os.kill(int(held), signal.SIGKILL)
        subprocess.run(["rm", "-rf", str(gone), str(lock) + ".stash"])
    assert _wait_for(lambda: {"pid": 6} in _rows(f)[0], 30), \
        ("the deferred row lands once that lock is gone", sorted(p.name for p in lock.iterdir()) if lock.is_dir() else "no lock",
         sorted(p.name for p in tmp_path.iterdir()))


def test_a_summary_row_that_arrives_after_the_look_is_waited_for(tmp_path):
    """Red before: the awk test read the file once at the launcher's exit, so a summary row its filter wrote 0.4 s later was missed (``0 == 1``)."""
    import threading

    f = tmp_path / "launcher_stderr.jsonl"
    f.write_text("".join(json.dumps({"pid": 5, "line": "x"}) + "\n" for _ in range(2)), encoding="utf-8")

    def late() -> None:
        time.sleep(0.4)
        with open(f, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"pid": 5, "summary": True}) + "\n")

    seen_at_exit = [r for r in _rows(f)[0] if r.get("summary")]
    assert seen_at_exit == [], "the premise: the old single look finds no summary row"
    t = threading.Thread(target=late, name="late-summary-writer")
    t.start()
    try:
        rows = _filter_rows(f, 5, wait_s=10)
    finally:
        t.join()
    assert sum(1 for r in rows if "line" in r) == 2 and sum(1 for r in rows if r.get("summary")) == 1, rows


def test_a_summary_row_that_never_arrives_returns_the_rows_there_are(tmp_path):
    f = tmp_path / "launcher_stderr.jsonl"
    f.write_text(json.dumps({"pid": 5, "line": "x"}) + "\n", encoding="utf-8")
    rows = _filter_rows(f, 5, wait_s=0.3)
    assert rows == [{"pid": 5, "line": "x"}], rows


@posix_only
def test_a_reap_mark_left_by_a_taker_that_died_is_cleared_and_the_lock_taken_over(tmp_path):
    """Row 100's takeover marks the dead owner's lock with a reap file (born with its taker's pid) before it reads the owner again. A taker killed while holding
    that mark must not keep the lock for ever: a later launcher sees the mark's taker is dead too, clears it, and takes the lock over."""
    h, env = _helpers(tmp_path, no_flock=True)
    f = tmp_path / "x.jsonl"
    _seed(f, 3)
    owner, taker = subprocess.Popen(["true"]), subprocess.Popen(["true"])
    owner.wait()
    taker.wait()
    lock = tmp_path / "x.jsonl.lock.d"
    lock.mkdir()
    (lock / "pid").write_text(str(owner.pid), encoding="utf-8")
    (lock / "reap").write_text(f"{taker.pid}\n", encoding="utf-8")
    subprocess.run(["bash", "-c", f'. "{h}"; OO_REC_LOCK_WAIT_MS=200; oo_rec_append "{f}" \'{{"pid":7}}\' 0 0'], env=env, check=True, timeout=30)
    assert _wait_for(lambda: {"pid": 7} in _rows(f)[0], 30), "the row lands"
    assert not lock.exists() and not list(tmp_path.glob("x.jsonl.lock.d.*")), "and no lock or leftover stays behind"


@posix_only
def test_a_dead_takers_mark_is_cleared_by_one_clearer_at_a_time_and_a_live_takers_mark_never(tmp_path):
    """The reads of row 100's first fix: two clearers that both read the same dead taker removed the mark one after the other, the second one a LIVE taker's new
    mark, so two takers moved the lock. A clearer now links "reap.clr" carrying its own pid and removes "reap" only while it is still the same file with the
    same dead pid. While a live clearer holds "reap.clr" nobody else clears; a dead clearer's "reap.clr" is cleared (never by age); a live taker's mark never is."""
    h, env = _helpers(tmp_path, no_flock=True)
    f = tmp_path / "x.jsonl"
    _seed(f, 3)
    owner, taker, clearer = subprocess.Popen(["true"]), subprocess.Popen(["true"]), subprocess.Popen(["true"])
    for p in (owner, taker, clearer):
        p.wait()
    live = subprocess.Popen(["sleep", "120"])
    lock = tmp_path / "x.jsonl.lock.d"
    run = ["bash", "-c", f'. "{h}"; OO_REC_LOCK_WAIT_MS=200; oo_rec_locked "{f}" true; echo "rc=$?"']
    try:
        for mark_pid, clr_pid in ((taker.pid, live.pid), (live.pid, None)):
            lock.mkdir(exist_ok=True)
            (lock / "pid").write_text(str(owner.pid), encoding="utf-8")
            (lock / "reap").write_text(f"{mark_pid}\n", encoding="utf-8")
            if clr_pid:
                (lock / "reap.clr").write_text(f"{clr_pid}\n", encoding="utf-8")
            r = subprocess.run(run, env=env, capture_output=True, text=True, timeout=30)
            assert "rc=99" in r.stdout, (mark_pid, r.stdout, r.stderr)
            assert (lock / "reap").read_text(encoding="utf-8").strip() == str(mark_pid), "the mark was not cleared"
            assert lock.is_dir() and not list(tmp_path.glob("x.jsonl.lock.d.*")), "and the lock was not moved"
            assert not [p for p in lock.iterdir() if p.name not in ("pid", "reap", "reap.clr")], "the launcher's own temp files are gone"
            for p in ("reap.clr", "reap"):
                (lock / p).unlink(missing_ok=True)
        # a clearer that died holding "reap.clr": it is cleared, then the dead taker's mark, then the lock is taken over and the command runs
        lock.mkdir(exist_ok=True)
        (lock / "pid").write_text(str(owner.pid), encoding="utf-8")
        (lock / "reap").write_text(f"{taker.pid}\n", encoding="utf-8")
        (lock / "reap.clr").write_text(f"{clearer.pid}\n", encoding="utf-8")
        r = subprocess.run(["bash", "-c", f'. "{h}"; OO_REC_LOCK_WAIT_MS=500; oo_rec_locked "{f}" true; echo "rc=$?"'],
                           env=env, capture_output=True, text=True, timeout=30)
        assert "rc=0" in r.stdout, (r.stdout, r.stderr)
        assert not lock.exists() and not list(tmp_path.glob("x.jsonl.lock.d.*")), "no lock or leftover stays behind"
    finally:
        live.kill()
        live.wait()


@posix_only
@pytest.mark.parametrize("links", [True, False], ids=["hard-links", "no-hard-links"])
@pytest.mark.parametrize("case", ["move-fails", "owner-alive-again"])
def test_a_taker_that_does_not_take_the_lock_over_removes_its_own_mark(tmp_path, case, links):
    """Under its mark the taker moves the lock only if the owner is STILL dead (a recycled pid is never taken for the dead owner) and only if the move works;
    in either other case it leaves the lock where it is. With hard links it removes its own mark (exclusively, by inode). Without them it takes only its pid
    out and leaves the mark directory: by the time it would remove the mark, that name can be another taker's live mark in a newer lock, and removing it lets
    two takers in (Opus read, 17 Nov). A pid-less mark keeps others out and goes with the lock."""
    h, env = _helpers(tmp_path, no_flock=True)
    f = tmp_path / "x.jsonl"
    _seed(f, 3)
    owner = subprocess.Popen(["true"])
    owner.wait()
    lock = tmp_path / "x.jsonl.lock.d"
    lock.mkdir()
    (lock / "pid").write_text(str(owner.pid), encoding="utf-8")
    if case == "move-fails":
        shim = 'mv() { case "$1" in *.lock.d) return 1 ;; esac; command mv "$@"; }; '
    else:  # the owner's pid reads dead at the first look and alive under the mark
        shim = (f'oo_pid_alive() {{ if [ "$1" = {owner.pid} ]; then [ -e "{tmp_path}/looked" ] && return 0; : > "{tmp_path}/looked"; return 1; fi; '
                'kill -0 "$1" 2>/dev/null; }; ')
    if not links:
        shim = 'ln() { return 1; }; ' + shim
    r = subprocess.run(["bash", "-c", f'. "{h}"; {shim}OO_REC_LOCK_WAIT_MS=100; oo_rec_locked "{f}" true; echo "rc=$?"'],
                       env=env, capture_output=True, text=True, timeout=30)
    assert "rc=99" in r.stdout, (r.stdout, r.stderr)
    assert lock.is_dir() and (lock / "pid").read_text(encoding="utf-8").strip() == str(owner.pid), "the lock was not moved"
    if links:
        assert [p.name for p in lock.iterdir()] == ["pid"], "and no mark or temp file was left in it"
    else:
        assert sorted(p.name for p in lock.iterdir()) == ["pid", "reap"], "the mark stays, and nothing else was left in it"
        assert list((lock / "reap").iterdir()) == [], "with its pid taken out: a taker that gave up never removes a mark by its name"


@posix_only
@pytest.mark.parametrize("mkdir_kind", ["mkdir", "mkdir-not-exclusive"])
@pytest.mark.parametrize("links", [True, False], ids=["hard-links", "no-hard-links"])
def test_eight_launchers_taking_over_one_dead_owners_lock_never_hold_it_two_at_once(tmp_path, links, mkdir_kind):
    """Row 100 itself, aimed at the takeover: eight launchers find the same dead owner's lock at once. Every one of them gets the lock in turn, and no two hold
    it at the same moment (each holder creates an exclusive file while it holds the lock and names both pids if somebody else's is already there).
    "mkdir-not-exclusive" is an mkdir that reports success on a directory that is already there: the uutils 0.10 mkdir of Ubuntu 26.04 does that when
    another process creates the name between its check and its create (CI, 17 Nov: two named holders). The lock must not rest on mkdir's exclusivity."""
    h, env = _helpers(tmp_path, no_flock=True)
    shim = 'mkdir() { command mkdir "$@" 2>/dev/null || [ -d "${!#}" ]; }; ' if mkdir_kind == "mkdir-not-exclusive" else ""
    for r in range(5):
        f = tmp_path / f"r{r}.jsonl"
        owner = subprocess.Popen(["true"])
        owner.wait()
        lock = tmp_path / f"r{r}.jsonl.lock.d"
        lock.mkdir()
        (lock / "pid").write_text(str(owner.pid), encoding="utf-8")
        held, log = tmp_path / f"held{r}", tmp_path / f"log{r}"
        # The detector: a holder creates the file with its pid exclusively (noclobber, O_EXCL; not mkdir, which is not exclusive everywhere, see
        # below) and removes it before it lets go, so ANY failed create is an overlap. It reads the other's pid back (it may be gone already: "?").
        body = (f'hold() {{ if ( set -C; echo "$BASHPID" > "{held}" ) 2>/dev/null; then :; '
                f'else o=$(cat "{held}" 2>/dev/null); echo "twice:$BASHPID:${{o:-?}}" >> "{log}"; fi; '
                f'echo in >> "{log}"; sleep 0.05; rm -f "{held}"; }}; '
                f'. "{h}"; {"" if links else "ln() { return 1; }; "}{shim}OO_REC_LOCK_WAIT_MS=20000; oo_rec_locked "{f}" hold; echo "rc=$?" >> "{log}"')
        procs = [subprocess.Popen(["bash", "-c", body], env=env) for _ in range(8)]
        for p in procs:
            p.wait(timeout=60)
        lines = log.read_text(encoding="utf-8").split()
        tools = subprocess.run(["bash", "-c", "for t in mv ln mkdir; do printf '%s ' \"$(readlink -f \"$(command -v $t)\")\"; $t --version 2>&1 | head -n 1; done"],
                               env=env, capture_output=True, text=True).stdout
        assert not [x for x in lines if x.startswith("twice:")], f"round {r}: two launchers held the lock at once {lines} (tools: {tools})"
        assert lines.count("in") == 8 and lines.count("rc=0") == 8, (r, lines, tools)
        assert not lock.exists() and not list(tmp_path.glob(f"r{r}.jsonl.lock.d.*")), "no lock or leftover stays behind"


@posix_only
def test_a_lock_directory_whose_pid_file_could_not_be_made_is_removed_not_left_for_ever(tmp_path):
    """Opus read, 17 Nov. The lock is held by whoever creates its pid file (_oo_rec_claim), not by the mkdir. When the mkdir works but the create fails for
    another reason (no inode or quota left), a directory with no pid file must not stay: nobody could ever take it over (no owner to judge), and every
    later launcher, and every deferred child, would wait on it for ever. The creator removes it again (only an empty one), and the next try takes the lock."""
    h, env = _helpers(tmp_path, no_flock=True)
    f = tmp_path / "x.jsonl"
    _seed(f, 3)
    flag = tmp_path / "failed_once"
    shim = (f'eval "_real_claim() $(declare -f _oo_rec_claim | tail -n +2)"; '
            f'_oo_rec_claim() {{ if [ ! -e "{flag}" ]; then : > "{flag}"; return 1; fi; _real_claim "$@"; }}; ')
    r = subprocess.run(["bash", "-c", f'. "{h}"; {shim}OO_REC_LOCK_WAIT_MS=2000; oo_rec_locked "{f}" true; echo "rc=$?"'],
                       env=env, capture_output=True, text=True, timeout=30)
    assert flag.exists(), "the first claim was made to fail"
    assert "rc=0" in r.stdout, (r.stdout, r.stderr)
    assert not (tmp_path / "x.jsonl.lock.d").exists(), "no lock directory left behind"


@posix_only
def test_where_the_filesystem_has_no_hard_links_a_dead_owners_lock_is_still_taken_over(tmp_path):
    """The linked reap mark needs hard links, which exFAT and some FUSE and SMB mounts do not have (and the no-flock path is macOS, where a data folder on an
    exFAT drive is ordinary). There `ln` always fails, and a takeover that only knew the linked mark would never take a dead owner's lock again: every row
    deferred for ever. With every `ln` failing, the directory mark (same name, born with its pid) takes over: the lock goes, the command runs, nothing is left
    behind; a dead taker's directory mark is cleared too, and a live taker's is left where it is."""
    h, env = _helpers(tmp_path, no_flock=True)
    f = tmp_path / "x.jsonl"
    _seed(f, 3)
    owner, taker = subprocess.Popen(["true"]), subprocess.Popen(["true"])
    owner.wait()
    taker.wait()
    live = subprocess.Popen(["sleep", "120"])
    lock = tmp_path / "x.jsonl.lock.d"
    try:
        # the last round has hard links: a directory mark left there (after a probe link failed once) is still judged and cleared, never linked into
        for mark_pid, links in ((None, False), (taker.pid, False), (live.pid, False), (taker.pid, True)):
            run = ["bash", "-c", f'. "{h}"; {"" if links else "ln() { return 1; }; "}OO_REC_LOCK_WAIT_MS=500; oo_rec_locked "{f}" true; echo "rc=$?"']
            lock.mkdir()
            (lock / "pid").write_text(str(owner.pid), encoding="utf-8")
            if mark_pid:
                (lock / "reap").mkdir()
                (lock / "reap" / "pid").write_text(str(mark_pid), encoding="utf-8")
            r = subprocess.run(run, env=env, capture_output=True, text=True, timeout=30)
            if mark_pid == live.pid:
                assert "rc=99" in r.stdout, (r.stdout, r.stderr)
                assert (lock / "reap" / "pid").read_text(encoding="utf-8") == str(live.pid), "a live taker's mark is left where it is"
                assert sorted(p.name for p in lock.iterdir()) == ["pid", "reap"] and [p.name for p in (lock / "reap").iterdir()] == ["pid"], \
                    "and nothing of the launcher's is left in the lock or nested in the mark"
                shutil.rmtree(lock)
                continue
            assert "rc=0" in r.stdout, (mark_pid, r.stdout, r.stderr)
            assert not lock.exists() and not list(tmp_path.glob("x.jsonl.lock.d.*")), "no lock or leftover stays behind"
    finally:
        live.kill()
        live.wait()


@posix_only
@pytest.mark.parametrize("mv_kind", ["native", "replaces"])
def test_without_hard_links_a_mark_that_appears_meanwhile_is_never_replaced_whatever_mv_does(tmp_path, mv_kind):
    """The directory mark (no hard links) must be exclusive on every system. It was first made under a temp name and RENAMED into place, which relied on `mv`
    moving a directory INTO a name that already exists; an `mv` that replaces the existing directory instead let a second taker take a live taker's mark from
    under it, and two launchers held the lock (CI, 17 Nov, the no-hard-links round of the eight-taker test). Here a live taker's mark appears just before this
    taker makes its own, under an `mv` that moves into (native) and one that replaces: either way the live mark stays as it was and the lock is not moved."""
    h, env = _helpers(tmp_path, no_flock=True)
    f = tmp_path / "x.jsonl"
    _seed(f, 3)
    owner = subprocess.Popen(["true"])
    owner.wait()
    live = subprocess.Popen(["sleep", "120"])
    lock = tmp_path / "x.jsonl.lock.d"
    lock.mkdir()
    (lock / "pid").write_text(str(owner.pid), encoding="utf-8")
    appear = (f'if command mkdir "{tmp_path}/appeared" 2>/dev/null; then command mkdir "{lock}/reap"; '
              f'printf "%s\\n" {live.pid} > "{lock}/reap/pid"; fi')
    shims = ('ln() { return 1; }; '
             f'mktemp() {{ [ "$1" != -d ] || {{ {appear}; }}; command mktemp "$@"; }}; mkdir() {{ case "$1" in */reap) {appear} ;; esac; command mkdir "$@"; }}; ')
    if mv_kind == "replaces":
        shims += 'mv() { if [ $# -eq 2 ] && [ -d "$1" ] && [ -d "$2" ]; then command rm -rf "$2"; fi; command mv "$@"; }; '
    try:
        r = subprocess.run(["bash", "-c", f'. "{h}"; {shims}OO_REC_LOCK_WAIT_MS=200; oo_rec_locked "{f}" true; echo "rc=$?"'],
                           env=env, capture_output=True, text=True, timeout=30)
        assert "rc=99" in r.stdout, (r.stdout, r.stderr)
        assert (lock / "reap" / "pid").read_text(encoding="utf-8").strip() == str(live.pid), "the live taker's mark is still its own"
        assert (lock / "pid").read_text(encoding="utf-8").strip() == str(owner.pid) and not list(tmp_path.glob("x.jsonl.lock.d.*")), "the lock was not moved"
    finally:
        live.kill()
        live.wait()


@posix_only
def test_without_hard_links_a_mark_left_with_no_pid_is_cleared_after_a_minute_of_the_waiters_own_clock_only(tmp_path):
    """A directory mark is made by mkdir and gets its pid just after, so a taker that dies between the two leaves a mark with no pid. A waiter clears it only
    once it has itself seen that same mark without a pid for a minute (bash's SECONDS), never by the mark's mtime, which a skewed SMB server or a FUSE exFAT
    driver can make look old at birth, and only if every look in that minute found it so: a mark with an old mtime is left alone, looks with gaps between them
    never add up, and a minute of looks a second apart clears it and the lock is taken over."""
    h, env = _helpers(tmp_path, no_flock=True)
    f = tmp_path / "x.jsonl"
    _seed(f, 3)
    owner = subprocess.Popen(["true"])
    owner.wait()
    lock = tmp_path / "x.jsonl.lock.d"
    lock.mkdir()
    (lock / "pid").write_text(str(owner.pid), encoding="utf-8")
    (lock / "reap").mkdir()
    os.utime(lock / "reap", (time.time() - 3600, time.time() - 3600))
    base = f'. "{h}"; ln() {{ return 1; }}; '
    r = subprocess.run(["bash", "-c", base + f'OO_REC_LOCK_WAIT_MS=200; oo_rec_locked "{f}" true; echo "rc=$?"'], env=env, capture_output=True, text=True, timeout=30)
    assert "rc=99" in r.stdout and (lock / "reap").is_dir(), ("an hour-old mtime alone clears nothing", r.stdout, r.stderr)
    # looks a second apart for a minute clear it; looks three seconds apart (the waiter was not watching in between) never add up
    gap3 = subprocess.run(["bash", "-c", base + f'sleep() {{ SECONDS=$((SECONDS + 3)); command sleep "$@"; }}; OO_REC_LOCK_WAIT_MS=2000; oo_rec_locked "{f}" true; echo "rc=$?"'],
                          env=env, capture_output=True, text=True, timeout=60)
    assert "rc=99" in gap3.stdout and (lock / "reap").is_dir(), ("looks with gaps never clear it", gap3.stdout, gap3.stderr)
    r = subprocess.run(["bash", "-c", base + f'sleep() {{ SECONDS=$((SECONDS + 1)); command sleep "$@"; }}; OO_REC_LOCK_WAIT_MS=2000; oo_rec_locked "{f}" true; echo "rc=$?"'],
                       env=env, capture_output=True, text=True, timeout=60)
    assert "rc=0" in r.stdout, (r.stdout, r.stderr)
    assert not lock.exists() and not list(tmp_path.glob("x.jsonl.lock.d.*")), "the mark was cleared, the lock taken over, nothing left behind"


_MINUTE_LOOKS = 'sleep() { SECONDS=$((SECONDS + 1)); command sleep "$@"; }; '  # every look a second apart: a minute of the waiter's clock in ~60 looks
# the lock's CMD: an O_EXCL file held for a moment, any failed create is a second holder (the detector of the eight-taker test, never the tool under suspicion)
_HOLD = ('hold() {{ ( set -C; : > "{t}/held" ) 2>/dev/null || echo twice >> "{t}/overlap"; command sleep 0.2; command rm -f "{t}/held"; '
         'printf "%s\\n" "$1" >> "{f}"; }}; ')


def _old(path: Path) -> None:
    os.utime(path, (time.time() - 3600, time.time() - 3600))


@posix_only
@pytest.mark.parametrize("links", [True, False], ids=["links", "no-links"])
def test_a_lock_whose_maker_was_killed_before_its_pid_file_is_taken_over_after_a_minute_and_said_so(tmp_path, links):
    """Row 172 (R744): a launcher killed between its mkdir and its pid create left a lock directory with no pid file, which nobody took over (it reads as a
    launcher about to write its pid), so every later row waited for ever behind it. Now a waiter takes it over once it has seen it so at every look for a minute
    of its own clock AND the directory's mtime is more than a minute old, and says so in one line. Not before the minute, not while the mtime is young, and
    never a lock with a pid file (an empty one waits for its own minute and mtime, R749: the tests at the end of this file)."""
    h, env = _helpers(tmp_path, no_flock=True)
    f = tmp_path / "x.jsonl"
    _seed(f, 3)
    lock = tmp_path / "x.jsonl.lock.d"
    nolinks = "" if links else "ln() { return 1; }; "
    # the maker is killed (SIGKILL, no code of its own runs) right after its mkdir, before its pid file
    subprocess.run(["bash", "-c", f'. "{h}"; _oo_rec_claim() {{ kill -9 $$; }}; oo_rec_append "{f}" \'{{"pid":4}}\' 0 0'], env=env, timeout=30)
    assert lock.is_dir() and list(lock.iterdir()) == [], "the premise: a lock directory with nothing in it"
    _old(lock)

    def run(pre: str, wait_ms: int) -> str:
        r = subprocess.run(["bash", "-c", f'. "{h}"; {nolinks}{pre}OO_REC_LOCK_WAIT_MS={wait_ms}; oo_rec_locked "{f}" '
                                          f'_oo_rec_append_trim "{f}" \'{{"pid":5}}\' 0 0; echo "rc=$?"'],
                           env=env, capture_output=True, text=True, timeout=90)
        return r.stdout + r.stderr

    out = run("", 300)
    assert "rc=99" in out and lock.is_dir(), ("a lock seen with no pid for less than a minute of the waiter's clock is waited for, however old", out)
    os.utime(lock)  # young again
    out = run(_MINUTE_LOOKS, 800)  # 81 looks: past the minute, and no more forks than that proves
    assert "rc=99" in out and lock.is_dir(), ("a minute of the waiter's clock is not enough while the directory's mtime is young", out)
    (lock / "pid").write_text("", encoding="utf-8")
    _old(lock)
    out = run(_MINUTE_LOOKS, 800)
    assert "rc=99" in out and lock.is_dir(), ("an empty pid file whose own mtime is young is not taken over (R749)", out)
    (lock / "pid").unlink()
    _old(lock)
    out = run(_MINUTE_LOOKS, 2000)
    assert "rc=0" in out, out
    assert {"pid": 5} in _rows(f)[0], "the row is written"
    assert not lock.exists() and not list(tmp_path.glob("x.jsonl.lock.d.dead.*")), "the lock was renamed away and removed, nothing left behind"
    note = (tmp_path / "x.jsonl.lock.d.cleared").read_text(encoding="utf-8")
    assert note.count("\n") == 1 and "had no owner pid for a minute" in note and str(lock) in note, note
    assert "had no owner pid for a minute" in out, "and the line is on stderr too"


@posix_only
def test_without_hard_links_a_lock_with_no_pid_holding_a_mark_with_no_pid_is_taken_over_too(tmp_path):
    """The reads of 18 Nov: a lock with no pid file holding a directory mark with no pid (its maker AND a taker killed between mkdir and claim). The mark is
    cleared after a minute of looks, then the lock is taken over. Red before the mtime test latched: each attempt's temp mark inside the lock made the lock
    young again, the waiter stopped looking at the mark for a minute, and the mark's minute started again, for ever."""
    h, env = _helpers(tmp_path, no_flock=True)
    f = tmp_path / "x.jsonl"
    _seed(f, 3)
    lock = tmp_path / "x.jsonl.lock.d"
    lock.mkdir()
    (lock / "reap").mkdir()
    _old(lock / "reap")
    _old(lock)
    r = subprocess.run(["bash", "-c", f'. "{h}"; ln() {{ return 1; }}; {_MINUTE_LOOKS}OO_REC_LOCK_WAIT_MS=4000; oo_rec_locked "{f}" '
                                      f'_oo_rec_append_trim "{f}" \'{{"pid":5}}\' 0 0; echo "rc=$?"'], env=env, capture_output=True, text=True, timeout=120)
    assert "rc=0" in r.stdout, (r.stdout, r.stderr)
    assert {"pid": 5} in _rows(f)[0] and not lock.exists() and "had no owner pid for a minute" in r.stderr, (r.stdout, r.stderr)


@posix_only
@pytest.mark.parametrize("links", [True, False], ids=["links", "no-links"])
def test_two_waiters_at_a_lock_left_with_no_pid_never_both_hold_it(tmp_path, links):
    """R744: two waiters that both reach the minute at once. The takeover is under the reap mark (one taker at a time) and by one rename, so one clears it,
    and the other waits for the lock its rival then holds: both rows land and the detector never sees two holders."""
    h, env = _helpers(tmp_path, no_flock=True)
    f = tmp_path / "x.jsonl"
    _seed(f, 3)
    lock = tmp_path / "x.jsonl.lock.d"
    lock.mkdir()
    _old(lock)
    nolinks = "" if links else "ln() { return 1; }; "
    hold = _HOLD.format(t=tmp_path, f=f)
    procs = [subprocess.Popen(["bash", "-c", f'. "{h}"; {nolinks}{_MINUTE_LOOKS}{hold}OO_REC_LOCK_WAIT_MS=3000; oo_rec_locked "{f}" hold \'{{"pid":{n}}}\'; '
                                             f'echo "rc=$?"'], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for n in (5, 6)]
    outs = [p.communicate(timeout=90) for p in procs]
    assert all("rc=0" in o for o, _ in outs), outs
    assert not (tmp_path / "overlap").exists(), "never two holders at once"
    rows = _rows(f)[0]
    assert {"pid": 5} in rows and {"pid": 6} in rows, rows
    assert sum(e.count("had no owner pid for a minute") for _, e in outs) == 1, ("one of them cleared it", outs)
    assert not lock.exists() and not list(tmp_path.glob("x.jsonl.lock.d.dead.*"))


@posix_only
@pytest.mark.parametrize("links", [True, False], ids=["links", "no-links"])
def test_a_slow_live_maker_that_writes_its_pid_under_the_takers_mark_keeps_its_lock(tmp_path, links):
    """R744: the worst case for the takeover, forced. A live launcher has made the lock and is slow to write its pid; a waiter has seen it with no pid for a
    minute and its mtime is old (both forced). The maker writes its pid only once the waiter, holding its mark, is in its re-check pause: the second look,
    just before the rename, finds it, so the waiter takes nothing over and waits; the maker's row lands under its own lock, never two holders."""
    h, env = _helpers(tmp_path, no_flock=True)
    f = tmp_path / "x.jsonl"
    _seed(f, 3)
    lock = tmp_path / "x.jsonl.lock.d"
    nolinks = "" if links else "ln() { return 1; }; "
    hold = _HOLD.format(t=tmp_path, f=f)
    # the maker writes its pid only once the waiter is in its re-check pause (the waiter's 1 s sleep says so, then waits for the pid, both bounded): forced, so
    # a loaded runner cannot reorder it, and without the pause the maker is never told and the waiter renames its lock away
    slow = (f'eval "$(declare -f _oo_rec_claim | sed "1s/_oo_rec_claim/_oo_real_claim/")"; '
            f'_oo_rec_claim() {{ i=0; while [ ! -e "{tmp_path}/go" ] && [ $i -lt 2000 ]; do command sleep 0.01; i=$((i + 1)); done; _oo_real_claim "$@"; }}; ')
    pause = (f'sleep() {{ SECONDS=$((SECONDS + 1)); if [ "$1" = 1 ]; then : > "{tmp_path}/go"; i=0; '
             f'while [ ! -e "{lock}/pid" ] && [ $i -lt 2000 ]; do command sleep 0.01; i=$((i + 1)); done; fi; command sleep "$@"; }}; ')
    maker = subprocess.Popen(["bash", "-c", f'. "{h}"; {nolinks}{hold}{slow}OO_REC_LOCK_WAIT_MS=60000; oo_rec_locked "{f}" hold \'{{"pid":4}}\'; echo "rc=$?"'],
                             env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        assert _wait_for(lock.is_dir, 30), "the maker made its lock"
        _old(lock)
        w = subprocess.run(["bash", "-c", f'. "{h}"; {nolinks}{pause}{hold}OO_REC_LOCK_WAIT_MS=3000; oo_rec_locked "{f}" hold \'{{"pid":5}}\'; '
                                          f'echo "rc=$?"'], env=env, capture_output=True, text=True, timeout=90)
        mo, me = maker.communicate(timeout=60)
    finally:
        if maker.poll() is None:
            maker.kill()
    assert "rc=0" in mo, (mo, me)
    assert "had no owner pid for a minute" not in w.stderr, ("a live maker's lock is never taken over", w.stdout, w.stderr)
    assert not (tmp_path / "overlap").exists(), "never two holders at once"
    assert not (tmp_path / "x.jsonl.lock.d.cleared").exists()
    assert {"pid": 4} in _rows(f)[0], "the maker's row lands"
    assert "rc=0" in w.stdout and {"pid": 5} in _rows(f)[0], ("and the waiter's, once the maker has released it", w.stdout, w.stderr)


@posix_only
@pytest.mark.parametrize("where", ["lock", "mark"])
def test_a_waiter_under_the_launchers_set_u_survives_a_lock_or_mark_with_no_pid(tmp_path, where):
    """The launcher runs with ``set -euo pipefail``, and the deferred child and the filter inherit it. The first look at a lock (or a directory mark) with no
    pid read the waiter's record variable before anything had set it: under ``set -u`` that is an "unbound variable" and the shell EXITS, so the waiter
    died with its row (row 172's first build: 1 to 2 of 8 exit and stop rows lost in the eight-launcher tests, under load, where a waiter meets a lock in
    the instant between its maker's mkdir and its pid). The directory mark's record had the same read since row 100, met only on a drive without links."""
    h, env = _helpers(tmp_path, no_flock=True)
    f = tmp_path / "x.jsonl"
    _seed(f, 3)
    lock = tmp_path / "x.jsonl.lock.d"
    lock.mkdir()
    pre = ""
    if where == "mark":
        dead = subprocess.Popen(["true"])
        dead.wait()
        (lock / "pid").write_text(str(dead.pid), encoding="utf-8")
        (lock / "reap").mkdir()
        pre = "ln() { return 1; }; "
    r = subprocess.run(["bash", "-c", f'set -euo pipefail; . "{h}"; {pre}OO_REC_LOCK_WAIT_MS=100; rc=0; oo_rec_locked "{f}" true || rc=$?; echo "rc=$rc"'],
                       env=env, capture_output=True, text=True, timeout=30)
    assert "rc=99" in r.stdout and "unbound" not in r.stderr, (r.stdout, r.stderr)


def test_the_filter_is_handed_every_helper_the_lock_calls():
    """The stderr filter's shell gets the helpers as text (oo_rec_lib) and has nothing else: a helper the lock calls but the text leaves out is "command not
    found" there, silently. The no-hard-links mark was such a helper (read of 17 Nov), so on such a drive the filter could never take a dead owner's lock over
    and its rows waited for ever. Every record helper that a handed helper calls must be handed too."""
    src = LAUNCH_SH.read_text(encoding="utf-8")
    block = src[src.index("OO_REC_LOCK_WAIT_MS="):src.index("# --- end of the evidence file helpers")]
    bodies = dict(re.findall(r"^([A-Za-z_][A-Za-z0-9_]*)\(\) \{(.*?)^\}", block, re.M | re.S))
    bodies.update(re.findall(r"^([A-Za-z_][A-Za-z0-9_]*)\(\) \{(.*?)\}$", block, re.M))
    handed = set(re.search(r"oo_rec_lib\(\) \{ declare -f ([^;]+);", block).group(1).split())
    called = {name for h in handed for name in bodies if name != h and re.search(rf"(?<![\w-]){re.escape(name)}(?![\w-])", bodies.get(h, ""))}
    assert "_oo_rec_reap_dir" in called, "the lock calls the no-hard-links mark"
    assert called <= handed, sorted(called - handed)


# --- R749 (row 182): a pid file that exists and is EMPTY ---------------------------------------------------------------------------------------------

_OLD_STAMP = "202001010000"  # touch -t, which GNU and BSD both read: a stamp years old, so find -mmin +1 sees it old


def _watch_empty_pid(lock: Path, stop: list[bool], seen: list[int]) -> None:
    """Open and read the lock's pid file as fast as possible: a read that finds the file and nothing in it is an empty pid seen by a waiter."""
    p = lock / "pid"
    while not stop[0]:
        try:
            with open(p, "rb") as fh:
                if fh.read() == b"":
                    seen[0] += 1
        except OSError:
            pass


@posix_only
@pytest.mark.parametrize("claim", ["bashpid", "no-bashpid"])
def test_a_claim_never_shows_a_waiter_an_empty_pid_file_even_when_the_write_is_slow(tmp_path, claim):
    """R749 part A. The claim made the pid file (O_EXCL) and then wrote the pid into it, so a waiter could find it there and EMPTY; a claimer killed in
    between left it so for ever (bash 3.2 forks an sh for that write: milliseconds). Now the pid is written to a temp file and linked to the name, so the
    name never exists without its pid. Forced: the write is made slow (0.3 s) and a watcher reads the pid file throughout. Red before: the watcher saw it
    empty on every claim."""
    import threading

    h, env = _helpers(tmp_path, no_flock=True)
    f = tmp_path / "x.jsonl"
    _seed(f, 3)
    lock = tmp_path / "x.jsonl.lock.d"
    slow = ('printf() { command sleep 0.3; builtin printf "$@"; }; ' if claim == "bashpid"
            else 'unset BASHPID; sh() { command sleep 0.3; command sh "$@"; }; ')
    stop, seen = [False], [0]
    t = threading.Thread(target=_watch_empty_pid, args=(lock, stop, seen), daemon=True)
    t.start()
    try:
        r = subprocess.run(["bash", "-c", f'. "{h}"; {slow}n=0; for i in 1 2 3 4 5; do oo_rec_locked "{f}" true && n=$((n + 1)); done; echo "ok=$n"'],
                           env=env, capture_output=True, text=True, timeout=60)
    finally:
        stop[0] = True
        t.join(5)
    assert "ok=5" in r.stdout, (r.stdout, r.stderr)
    assert seen[0] == 0, f"a waiter read an empty pid file {seen[0]} times"
    assert not lock.exists() and not list(tmp_path.glob("x.jsonl.lock.d*")), "nothing left behind, no temp file either"


@posix_only
def test_two_thousand_bash_3_2_style_claims_never_show_an_empty_pid_file(tmp_path):
    """R749 part A, unforced: about 2000 claims the bash 3.2 way (no BASHPID, the pid written by a forked sh) beside a watcher. Red before: the sh fork is
    a window of milliseconds, and the watcher finds the pid file empty in it."""
    import threading

    h, env = _helpers(tmp_path, no_flock=True)
    f = tmp_path / "x.jsonl"
    _seed(f, 3)
    lock = tmp_path / "x.jsonl.lock.d"
    stop, seen = [False], [0]
    t = threading.Thread(target=_watch_empty_pid, args=(lock, stop, seen), daemon=True)
    t.start()
    try:
        r = subprocess.run(["bash", "-c", f'. "{h}"; unset BASHPID; n=0; i=0; while [ $i -lt 2000 ]; do i=$((i + 1)); _oo_rec_take "{lock}" && n=$((n + 1)); '
                                          f'command rm -rf "{lock}"; done; echo "ok=$n"'], env=env, capture_output=True, text=True, timeout=300)
    finally:
        stop[0] = True
        t.join(5)
    assert "ok=2000" in r.stdout, (r.stdout[-300:], r.stderr[-300:])
    assert seen[0] == 0, f"a waiter read an empty pid file {seen[0]} times in 2000 claims"


@posix_only
@pytest.mark.parametrize("case", ["no-links", "temp-write-fails"])
def test_the_claim_falls_back_to_the_o_excl_create_without_links_or_a_writable_temp_file(tmp_path, case):
    """R749 part A keeps the noclobber claim where the link cannot be made: a drive without hard links (ln always fails, and the name is still free), and a
    temp file that could not be written (a full disk: the first write fails). The claim still holds the lock with this shell's pid in it, and leaves no
    temp file. Red before: no link was ever tried, and a failed first write left the pid file empty."""
    h, env = _helpers(tmp_path, no_flock=True)
    lock = tmp_path / "x.lock.d"
    lock.mkdir()
    if case == "no-links":
        pre = f'ln() {{ echo tried >> "{tmp_path}/ln"; return 1; }}; '
    else:
        # the first write fails, whichever way this bash writes its pid (printf with BASHPID, a forked sh without it: bash 3.2, macOS)
        pre = ('printf() { _n=$((${_n:-0} + 1)); [ "$_n" -gt 1 ] || return 1; builtin printf "$@"; }; '
               'sh() { _n=$((${_n:-0} + 1)); [ "$_n" -gt 1 ] || return 1; command sh "$@"; }; ')
    r = subprocess.run(["bash", "-c", f'. "{h}"; {pre}_oo_rec_claim "{lock}/pid"; echo "rc=$? me=${{BASHPID:-$$}}"; _oo_rec_claim "{lock}/pid"; echo "again=$?"'],
                       env=env, capture_output=True, text=True, timeout=30)
    assert "rc=0" in r.stdout and "again=1" in r.stdout, (r.stdout, r.stderr)
    me = re.search(r"me=(\d+)", r.stdout).group(1)
    assert (lock / "pid").read_text(encoding="utf-8").strip() == me, "the claim holds this shell's pid"
    assert [p.name for p in lock.iterdir()] == ["pid"], "no temp file left"
    if case == "no-links":
        assert (tmp_path / "ln").exists(), "the link was tried first"


def _empty_pid_lock(tmp_path: Path, h: Path, env: dict[str, str]) -> Path:
    """A lock whose maker was killed (SIGKILL) between the create of its pid file and the write of its pid: the claim of an older build, or of a drive
    without links, forced."""
    f = tmp_path / "x.jsonl"
    lock = tmp_path / "x.jsonl.lock.d"
    subprocess.run(["bash", "-c", f'. "{h}"; _oo_rec_claim() {{ set -C; : > "$1"; kill -9 $$; }}; oo_rec_append "{f}" \'{{"pid":4}}\' 0 0'],
                   env=env, timeout=30)
    assert lock.is_dir() and [p.name for p in lock.iterdir()] == ["pid"] and (lock / "pid").stat().st_size == 0, "the premise: an empty pid file"
    return lock


@posix_only
@pytest.mark.parametrize("links", [True, False], ids=["links", "no-links"])
def test_a_lock_whose_pid_file_was_left_empty_is_taken_over_after_a_minute_and_only_then(tmp_path, links):
    """R749 part B (row 182, amending R744 #3). A claimer killed between the create of its pid file and the write left the lock with an EMPTY pid file,
    which nobody took over, so every later row waited for ever behind it. Now it is taken over by R744's rules: a minute of the waiter's own looks, the lock
    directory's mtime AND the pid file's over a minute old, and the re-check under the mark. Not before the minute, not while either mtime is young, never
    a pid file with anything in it. Red before: the last stage waited (rc=99)."""
    h, env = _helpers(tmp_path, no_flock=True)
    f = tmp_path / "x.jsonl"
    _seed(f, 3)
    lock = _empty_pid_lock(tmp_path, h, env)
    pid = lock / "pid"
    nolinks = "" if links else "ln() { return 1; }; "

    def run(pre: str, wait_ms: int) -> str:
        r = subprocess.run(["bash", "-c", f'. "{h}"; {nolinks}{pre}OO_REC_LOCK_WAIT_MS={wait_ms}; oo_rec_locked "{f}" '
                                          f'_oo_rec_append_trim "{f}" \'{{"pid":5}}\' 0 0; echo "rc=$?"'],
                           env=env, capture_output=True, text=True, timeout=90)
        return r.stdout + r.stderr

    _old(pid)
    _old(lock)
    out = run("", 300)
    assert "rc=99" in out and pid.exists(), ("seen for less than a minute of the waiter's clock: waited for, however old", out)
    os.utime(lock)
    out = run(_MINUTE_LOOKS, 800)
    assert "rc=99" in out and pid.exists(), ("the lock directory's mtime is young", out)
    _old(lock)
    os.utime(pid)
    out = run(_MINUTE_LOOKS, 800)
    assert "rc=99" in out and pid.exists(), ("the pid file's mtime is young", out)
    pid.write_text("abc\n", encoding="utf-8")
    _old(pid)
    _old(lock)
    out = run(_MINUTE_LOOKS, 800)
    assert "rc=99" in out and pid.exists(), ("a pid file with anything in it is never taken over this way", out)
    os.truncate(pid, 0)
    _old(pid)
    _old(lock)
    out = run(_MINUTE_LOOKS, 2000)
    assert "rc=0" in out, out
    assert {"pid": 5} in _rows(f)[0], "the row is written"
    assert not lock.exists() and not list(tmp_path.glob("x.jsonl.lock.d.dead.*")), "renamed away and removed, nothing left behind"
    note = (tmp_path / "x.jsonl.lock.d.cleared").read_text(encoding="utf-8")
    assert note.count("\n") == 1 and "had no owner pid for a minute" in note and str(lock) in note, note
    assert "had no owner pid for a minute" in out, "and the line is on stderr too"


@posix_only
@pytest.mark.parametrize("links", [True, False], ids=["links", "no-links"])
def test_an_empty_pid_file_replaced_by_another_starts_the_minute_again(tmp_path, links):
    """R749: the record is keyed by the pid file's inode too. An empty pid file replaced by ANOTHER empty one (a new claimer's, killed the same way) is a
    new state: its minute starts at the replacement, whatever the first one's minute said. Forced at the waiter's 30th look, both mtimes kept old. Red
    before: the last stage waited (rc=99)."""
    h, env = _helpers(tmp_path, no_flock=True)
    f = tmp_path / "x.jsonl"
    _seed(f, 3)
    lock = _empty_pid_lock(tmp_path, h, env)
    _old(lock / "pid")
    _old(lock)
    nolinks = "" if links else "ln() { return 1; }; "
    # the new file is made beside the old one and renamed over it, so its inode cannot be the old one's
    # the waiter's clock is a look counter here: SECONDS also counts real time since its last assignment, so "SECONDS + 1" can skip a value (the Opus read
    # of 19 Nov saw 29 30 31 33) and a swap keyed on one value can be skipped; a counter assigned at every look keeps one look one second
    swap = (f'sleep() {{ _k=$((${{_k:-0}} + 1)); SECONDS=$_k; if [ "$_k" -eq 30 ]; then : > "{lock}/pid.new"; command touch -t {_OLD_STAMP} "{lock}/pid.new"; '
            f'command mv -f "{lock}/pid.new" "{lock}/pid"; command touch -t {_OLD_STAMP} "{lock}"; fi; command sleep "$@"; }}; ')

    def run(wait_ms: int) -> str:
        r = subprocess.run(["bash", "-c", f'. "{h}"; {nolinks}{swap}OO_REC_LOCK_WAIT_MS={wait_ms}; oo_rec_locked "{f}" '
                                          f'_oo_rec_append_trim "{f}" \'{{"pid":5}}\' 0 0; echo "rc=$?"'],
                           env=env, capture_output=True, text=True, timeout=120)
        return r.stdout + r.stderr

    ino = (lock / "pid").stat().st_ino
    out = run(800)  # 81 looks: past the first file's minute, short of the second's
    assert "rc=99" in out and lock.is_dir(), ("the replacement started the minute again", out)
    assert (lock / "pid").stat().st_ino != ino, "the premise: the pid file was replaced"
    out = run(2000)  # SECONDS starts at 0 again in a new shell, so the swap comes again at look 30 and the minute runs from there
    assert "rc=0" in out and not lock.exists(), out
    assert {"pid": 5} in _rows(f)[0]


@posix_only
@pytest.mark.parametrize("links", [True, False], ids=["links", "no-links"])
def test_two_waiters_at_a_lock_left_with_an_empty_pid_file_never_both_hold_it(tmp_path, links):
    """R749: two waiters that both reach the minute at an empty pid file. One clears it under the reap mark, the other waits for its rival's lock: both rows
    land, the O_EXCL detector never sees two holders. Red before: neither took it over."""
    h, env = _helpers(tmp_path, no_flock=True)
    f = tmp_path / "x.jsonl"
    _seed(f, 3)
    lock = _empty_pid_lock(tmp_path, h, env)
    _old(lock / "pid")
    _old(lock)
    nolinks = "" if links else "ln() { return 1; }; "
    hold = _HOLD.format(t=tmp_path, f=f)
    procs = [subprocess.Popen(["bash", "-c", f'. "{h}"; {nolinks}{_MINUTE_LOOKS}{hold}OO_REC_LOCK_WAIT_MS=3000; oo_rec_locked "{f}" hold \'{{"pid":{n}}}\'; '
                                             f'echo "rc=$?"'], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for n in (5, 6)]
    outs = [p.communicate(timeout=90) for p in procs]
    assert all("rc=0" in o for o, _ in outs), outs
    assert not (tmp_path / "overlap").exists(), "never two holders at once"
    rows = _rows(f)[0]
    assert {"pid": 5} in rows and {"pid": 6} in rows, rows
    assert sum(e.count("had no owner pid for a minute") for _, e in outs) == 1, ("one of them cleared it", outs)
    assert not lock.exists() and not list(tmp_path.glob("x.jsonl.lock.d.dead.*"))


@posix_only
@pytest.mark.parametrize("links", [True, False], ids=["links", "no-links"])
def test_a_slow_live_holder_that_writes_its_pid_during_the_takers_pause_keeps_its_lock(tmp_path, links):
    """R749, the worst case forced: a LIVE launcher made its pid file and is slow to write the pid into it (a full disk that clears, a stopped process), a
    waiter has seen it empty for a minute and both mtimes are old. The holder writes its pid only once the waiter, holding its mark, is in its 1 s re-check
    pause: the second look finds a pid, so nothing is taken over; both rows land, never two holders. Red before: the waiter never judged the lock at all
    (it never reached the pause)."""
    h, env = _helpers(tmp_path, no_flock=True)
    f = tmp_path / "x.jsonl"
    _seed(f, 3)
    lock = tmp_path / "x.jsonl.lock.d"
    nolinks = "" if links else "ln() { return 1; }; "
    hold = _HOLD.format(t=tmp_path, f=f)
    slow = (f'_oo_rec_claim() {{ ( set -C; : > "$1" ) 2>/dev/null || return 1; : > "{tmp_path}/made"; i=0; '
            f'while [ ! -e "{tmp_path}/go" ] && [ $i -lt 2000 ]; do command sleep 0.01; i=$((i + 1)); done; builtin printf "%s\\n" "${{BASHPID:-$$}}" > "$1"; }}; ')
    pause = (f'sleep() {{ SECONDS=$((SECONDS + 1)); if [ "$1" = 1 ]; then : > "{tmp_path}/go"; i=0; '
             f'while [ ! -s "{lock}/pid" ] && [ $i -lt 2000 ]; do command sleep 0.01; i=$((i + 1)); done; fi; command sleep "$@"; }}; ')
    maker = subprocess.Popen(["bash", "-c", f'. "{h}"; {nolinks}{hold}{slow}OO_REC_LOCK_WAIT_MS=60000; oo_rec_locked "{f}" hold \'{{"pid":4}}\'; echo "rc=$?"'],
                             env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        assert _wait_for((tmp_path / "made").exists, 30), "the holder made its empty pid file"
        _old(lock / "pid")
        _old(lock)
        w = subprocess.run(["bash", "-c", f'. "{h}"; {nolinks}{pause}{hold}OO_REC_LOCK_WAIT_MS=3000; oo_rec_locked "{f}" hold \'{{"pid":5}}\'; '
                                          f'echo "rc=$?"'], env=env, capture_output=True, text=True, timeout=90)
        mo, me = maker.communicate(timeout=60)
    finally:
        if maker.poll() is None:
            maker.kill()
    assert (tmp_path / "go").exists(), ("the waiter reached its re-check pause under the mark", w.stdout, w.stderr)
    assert "rc=0" in mo, (mo, me)
    assert "had no owner pid for a minute" not in w.stderr, ("a live holder's lock is never taken over", w.stdout, w.stderr)
    assert not (tmp_path / "overlap").exists(), "never two holders at once"
    assert not (tmp_path / "x.jsonl.lock.d.cleared").exists()
    assert {"pid": 4} in _rows(f)[0], "the holder's row lands"
    assert "rc=0" in w.stdout and {"pid": 5} in _rows(f)[0], ("and the waiter's, once the holder has released it", w.stdout, w.stderr)


@posix_only
@pytest.mark.parametrize("links", [True, False], ids=["links", "no-links"])
def test_a_waiter_under_the_launchers_set_u_takes_over_a_lock_with_an_empty_pid_file(tmp_path, links):
    """R749 under the launcher's own ``set -euo pipefail``: the new state and its record are read with nothing set before, and a takeover completes. Red
    before: it waited (rc=99)."""
    h, env = _helpers(tmp_path, no_flock=True)
    f = tmp_path / "x.jsonl"
    _seed(f, 3)
    lock = _empty_pid_lock(tmp_path, h, env)
    _old(lock / "pid")
    _old(lock)
    nolinks = "" if links else "ln() { return 1; }; "
    r = subprocess.run(["bash", "-c", f'set -euo pipefail; . "{h}"; {nolinks}{_MINUTE_LOOKS}OO_REC_LOCK_WAIT_MS=2000; rc=0; '
                                      f'oo_rec_locked "{f}" _oo_rec_append_trim "{f}" \'{{"pid":5}}\' 0 0 || rc=$?; echo "rc=$rc"'],
                       env=env, capture_output=True, text=True, timeout=90)
    assert "rc=0" in r.stdout and "unbound" not in r.stderr, (r.stdout, r.stderr)
    assert {"pid": 5} in _rows(f)[0] and not lock.exists()


@posix_only
@pytest.mark.parametrize("kind", ["directory", "link-to-directory"])
def test_a_pid_name_that_is_a_directory_is_never_claimed_by_the_link(tmp_path, kind):
    """The security read of R749 (19 Nov): ``ln TEMP NAME`` where NAME is a directory, or a link to one, puts the link INSIDE it and succeeds (GNU and BSD
    alike), so every claimer of such a lock "won" it at once. The claim is now won only when NAME is that very temp file; anything else is a lost claim,
    and the link it made inside is removed. Red on this PR's first head; main's noclobber create refused the name too."""
    h, env = _helpers(tmp_path, no_flock=True)
    lock = tmp_path / "x.lock.d"
    lock.mkdir()
    inner = tmp_path / "inner"
    inner.mkdir()
    if kind == "directory":
        (lock / "pid").mkdir()
        inner = lock / "pid"
    else:
        (lock / "pid").symlink_to(inner)
    r = subprocess.run(["bash", "-c", f'. "{h}"; _oo_rec_claim "{lock}/pid"; echo "rc=$?"; _oo_rec_claim "{lock}/pid"; echo "rc=$?"'],
                       env=env, capture_output=True, text=True, timeout=30)
    assert r.stdout.count("rc=1") == 2, (r.stdout, r.stderr)
    assert list(inner.iterdir()) == [], "the link made inside is removed"
    assert sorted(p.name for p in lock.iterdir()) == ["pid"], "no temp file left"
