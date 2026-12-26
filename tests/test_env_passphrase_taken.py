"""The passphrases a process is started with leave its environment once the store has read them (core fold 4, 2026-10-07).

A process the app starts by ``exec`` with the parent's environment (the standard library's resource tracker, its forkserver) holds
a copy of whatever the environment holds, and no code of ours has run in it to guard that copy. So ``src/database/connect.py``
moves ``OO_DB_PASSPHRASE`` (and ``OO_KEY_PASSPHRASE``) out of ``os.environ`` into ``secret_scrub`` at import, and the app reads
them from there. These tests start real processes, and read what the paths that need a passphrase still get.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from src.monitoring import core_guard, engine_text
from src.monitoring import secret_scrub as S
from tests._child_env import windows_system_env
from tests.os_scope import scope_os

ROOT = Path(__file__).resolve().parents[1]
PASS = "Qv9#taken-from-the-environment'Lm2"
KEY_PASS = "Zk4#signing-wrap-taken'Rt7"

_CHILD = """
import os, subprocess, sys
def _environ_of(pid):
    # A process in the middle of its exec has an empty environment: read until it has one (PATH is always passed), so "clean" is never
    # the answer for a process that was read too early. Read only once it HAS exec'd (its command line is no longer this process's):
    # between fork and exec /proc shows this process's own start-time environment, which held the passphrase, so a slow runner read
    # it there and reported the passphrase in a process that never had it (seen once on CI, #2695).
    import time
    own = open('/proc/self/cmdline', 'rb').read()
    data = b''
    for _ in range(200):
        if open(f'/proc/{{pid}}/cmdline', 'rb').read() not in (b'', own):
            data = open(f'/proc/{{pid}}/environ', 'rb').read()
            if b'PATH=' in data:
                break
        time.sleep(0.05)
    assert b'PATH=' in data, 'the environment never appeared'
    return data
from src.database import connect
from src.monitoring import secret_scrub as S
assert 'OO_DB_PASSPHRASE' not in os.environ and 'OO_KEY_PASSPHRASE' not in os.environ, 'still in the environment'
assert connect.get_passphrase() == {passphrase!r}, 'the store lost it'
assert S.env_secret('OO_KEY_PASSPHRASE') == {key!r}
assert set(S.taken_environment()) == {{'OO_DB_PASSPHRASE', 'OO_KEY_PASSPHRASE'}}
seen = subprocess.run([sys.executable, '-c', 'import os; print(sorted(k for k in os.environ if k.startswith("OO_")))'],
                      capture_output=True, text=True).stdout
assert 'PASSPHRASE' not in seen, seen
if sys.platform.startswith('linux'):
    from multiprocessing import resource_tracker
    resource_tracker.ensure_running()
    pid = resource_tracker._resource_tracker._pid
    environ = _environ_of(pid)
    assert b'PASSPHRASE' not in environ and {passphrase!r}.encode() not in environ, 'the resource tracker holds it'
    from multiprocessing import forkserver
    forkserver.ensure_running()
    fpid = forkserver._forkserver._forkserver_pid
    assert fpid and fpid != pid
    fenv = _environ_of(fpid)
    assert b'PASSPHRASE' not in fenv and {passphrase!r}.encode() not in fenv, 'the forkserver holds it'
print('ok')
"""


def _run(code: str, tmp_path, **extra) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-c", code],
        cwd=ROOT,
        env={
            "PYTHONPATH": str(ROOT), "PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "OO_DATA_DIR": str(tmp_path / "data"),
            "PYTHONDONTWRITEBYTECODE": "1", "OO_DB_PASSPHRASE": PASS, "OO_KEY_PASSPHRASE": KEY_PASS, **windows_system_env(), **extra,
        },
        capture_output=True, text=True, timeout=120,
    )


def test_a_child_started_after_the_store_is_imported_holds_no_passphrase(tmp_path):
    """MUTATION TARGET: the ``take_from_environment`` call in ``connect.py``. Includes the resource tracker the standard library
    starts by ``exec`` with the parent's environment, which holds the passphrase of a scripted start when nothing took it out."""
    proc = _run(_CHILD.format(passphrase=PASS, key=KEY_PASS), tmp_path)
    assert proc.returncode == 0 and proc.stdout.strip() == "ok", proc.stderr[-1500:]


def test_the_control_without_the_take_the_child_does_hold_it(tmp_path):
    """The control: the same child, with the take replaced, fails on the first assertion."""
    code = "from src.monitoring import secret_scrub as S\nS.take_from_environment = lambda *a, **k: None\n" + _CHILD.format(
        passphrase=PASS, key=KEY_PASS
    )
    proc = _run(code, tmp_path)
    assert proc.returncode != 0 and "still in the environment" in proc.stderr


@pytest.fixture
def taken(monkeypatch):
    monkeypatch.delenv("OO_DB_PASSPHRASE", raising=False)
    monkeypatch.delenv("OO_KEY_PASSPHRASE", raising=False)
    monkeypatch.setattr(S, "_TAKEN", {"OO_DB_PASSPHRASE": PASS, "OO_KEY_PASSPHRASE": KEY_PASS})
    monkeypatch.setattr("src.database.connect._passphrase", None)


def test_take_moves_the_variables_and_keeps_them_readable(monkeypatch):
    monkeypatch.setattr(S, "_TAKEN", {})
    monkeypatch.setenv("OO_DB_PASSPHRASE", PASS)
    monkeypatch.setenv("OO_KEY_PASSPHRASE", KEY_PASS)
    monkeypatch.setenv("OO_TEST_KEEP", "kept")
    S.take_from_environment()
    import os

    assert "OO_DB_PASSPHRASE" not in os.environ and "OO_KEY_PASSPHRASE" not in os.environ and os.environ["OO_TEST_KEEP"] == "kept"
    assert S.env_secret("OO_DB_PASSPHRASE") == PASS and S.taken_environment() == {"OO_DB_PASSPHRASE": PASS, "OO_KEY_PASSPHRASE": KEY_PASS}
    monkeypatch.setenv("OO_DB_PASSPHRASE", "set later by an operator's code")
    assert S.env_secret("OO_DB_PASSPHRASE") == "set later by an operator's code", "the environment's own value wins when there is one"
    assert S.env_secret("OO_NOT_A_PASSPHRASE") is None


def test_what_was_taken_is_still_scrubbed_from_every_text(taken):
    assert PASS in (S.held_passphrases() or ()) and KEY_PASS in (S.held_passphrases() or ())
    assert PASS not in S.scrubbed(f"the store refused {PASS}")
    assert PASS not in engine_text.engine_text(RuntimeError(f"PRAGMA key = '{PASS}'"))


def test_the_signing_keys_are_still_wrapped_by_the_taken_key_passphrase(taken):
    from src.custody import signing

    assert signing._passphrase() == KEY_PASS.encode("utf-8")


class _Restarted(BaseException):
    """What the stand-ins raise where the real call never comes back."""


def _restart(monkeypatch, system: str) -> dict:
    """``_restart_process`` as ``system`` runs it, on any machine, with what it would start seen instead of started: POSIX replaces
    the process, Windows runs the app as a child of the waiting page and ends with its status."""
    from src.safety import data_volume

    seen: dict = {}

    class Child:
        def __init__(self, argv, env):
            seen.update(exe=argv[0], argv=argv, env=env)

        def wait(self):
            return 7

    def replace(exe, argv, env):
        seen.update(exe=exe, argv=argv, env=env)
        raise _Restarted

    def leave(status):
        seen["status"] = status
        raise _Restarted

    monkeypatch.setattr(subprocess, "Popen", Child)
    scope_os(monkeypatch, data_volume, name=system, execve=replace, _exit=leave)
    if system == "nt":
        with pytest.raises(OSError, match="cannot replace a running process"):
            data_volume._restart_process()  # a running app: its caller shuts it down, nothing is started
        assert not seen
    with pytest.raises(_Restarted):
        data_volume._restart_process(wait=True)
    assert seen["exe"] == sys.executable == seen["argv"][0] and seen.get("status") == (7 if system == "nt" else None)
    return seen


@pytest.mark.parametrize("system", ["posix", "nt"])
def test_a_data_drive_restart_hands_the_new_process_what_was_taken_and_nothing_else(taken, monkeypatch, system):
    """MUTATION TARGET: ``_restart_process`` going back to ``os.execv``, which hands the new process the environment as it is NOW:
    one without the passphrase, so a scripted install would come back up locked."""
    monkeypatch.setenv("OO_TEST_KEEP", "kept")
    seen = _restart(monkeypatch, system)
    assert seen["env"]["OO_DB_PASSPHRASE"] == PASS and seen["env"]["OO_KEY_PASSPHRASE"] == KEY_PASS and seen["env"]["OO_TEST_KEEP"] == "kept"
    import os

    assert "OO_DB_PASSPHRASE" not in os.environ, "this process's own environment is untouched"


@pytest.mark.parametrize("system", ["posix", "nt"])
def test_a_key_typed_into_the_unlock_page_is_not_handed_to_the_restarted_process(monkeypatch, system):
    monkeypatch.setattr(S, "_TAKEN", {})
    monkeypatch.delenv("OO_DB_PASSPHRASE", raising=False)
    monkeypatch.setattr("src.database.connect._passphrase", "typed-into-the-page-91")
    seen = _restart(monkeypatch, system)
    assert "typed-into-the-page-91" not in repr(seen["env"]) and "OO_DB_PASSPHRASE" not in seen["env"]


@pytest.mark.skipif(os.name == "nt", reason="the claim is about a machine with no windll: on Windows the real calls answer")
def test_the_windows_calls_themselves_return_none_and_never_raise_where_there_is_no_windows(monkeypatch):
    """The seams the Windows tests stand in for, run for real with the platform name set: on a machine with no ``windll`` or
    ``ucrtbase`` they answer ``None`` and do nothing, so a platform check that was wrong would be a quiet failure, not a crash."""
    monkeypatch.setattr(sys, "platform", "win32")
    assert core_guard._win_error_mode() is None
    assert core_guard._win_abort_flags() is None
    assert core_guard._win_abort_flags(0, 0x3) is None
    assert core_guard._win_set_error_mode(0x2) is None


# --------------------------------------------------------------------------- #
#  A take that fails leaves a record, and a value set later hides no taken one
# --------------------------------------------------------------------------- #
def test_a_pop_that_raises_is_recorded_by_its_class_and_never_by_its_text(monkeypatch):
    """MUTATION TARGET: ``take_from_environment``'s recording (it was a bare suppress: the passphrase stayed in the environment with
    no trace)."""
    class Env(dict):
        def pop(self, *a, **k):
            raise PermissionError(f"cannot pop {PASS}")

    monkeypatch.setattr(S, "_TAKE_FAILED", [])
    scope_os(monkeypatch, S, environ=Env(OO_DB_PASSPHRASE=PASS))
    S.take_from_environment()
    assert S.take_failed() == ["PermissionError", "PermissionError"]
    assert PASS not in repr(S.take_failed())


def test_the_boot_record_names_a_failed_take_and_the_variables_still_in_the_environment(monkeypatch):
    from src.monitoring import session_history

    monkeypatch.setattr(S, "_TAKE_FAILED", ["PermissionError"])
    monkeypatch.setenv("OO_DB_PASSPHRASE", PASS)
    monkeypatch.delenv("OO_KEY_PASSPHRASE", raising=False)
    monkeypatch.setattr("src.database.connect._TAKE_FAILED", "ImportError")
    got = session_history._boot_env_take()
    assert got == {"store_imported": True, "still_in_environment": ["OO_DB_PASSPHRASE"], "take_failed": ["PermissionError", "ImportError"]}
    assert PASS not in repr(got)


def test_the_boot_record_of_a_clean_take_says_so(monkeypatch):
    from src.monitoring import session_history

    monkeypatch.setattr(S, "_TAKE_FAILED", [])
    monkeypatch.delenv("OO_DB_PASSPHRASE", raising=False)
    monkeypatch.delenv("OO_KEY_PASSPHRASE", raising=False)
    monkeypatch.setattr("src.database.connect._TAKE_FAILED", None)
    assert session_history._boot_env_take() == {"store_imported": True, "still_in_environment": [], "take_failed": []}


def test_a_value_set_in_the_environment_later_hides_neither_it_nor_the_taken_one(taken, monkeypatch):
    """MUTATION TARGET: ``held_passphrases`` reading one value per name (the environment's, when set, over the taken one)."""
    later = "set-later-by-an-operators-code-55"
    monkeypatch.setenv("OO_DB_PASSPHRASE", later)
    held = S.held_passphrases() or ()
    assert PASS in held and later in held
    text = S.scrubbed(f"a {PASS} and a {later}")
    assert PASS not in text and later not in text


def test_the_ephemeral_child_is_handed_what_was_taken(taken, monkeypatch):
    """MUTATION TARGET: ``taken_environment()`` in ``_environment`` (``src/safety/ephemeral.py``), which starts a process that is this
    program again, as the data-volume restart does. A no-op today (nothing imports the store before it), and pinned for the day
    something does."""
    from src.api import main
    from src.safety import ephemeral

    for name in ("OO_DATA_DIR", "OO_AUDIT_DIR", "OO_AUDIT_EARLIER_DIR"):  # the launcher's part sets these for its own process: the next tests get them back
        monkeypatch.setenv(name, os.environ[name])
    seen: dict = {}
    monkeypatch.setattr(ephemeral._Child, "run", lambda self, argv, env: seen.update(env=env))
    main._run_ephemeral(["serve"])
    assert seen["env"]["OO_DB_PASSPHRASE"] == PASS and seen["env"]["OO_KEY_PASSPHRASE"] == KEY_PASS
    assert seen["env"]["OO_EPHEMERAL"] == "0"


def test_before_the_store_is_imported_no_name_is_reported_as_a_failed_take(monkeypatch):
    """The take runs at the first import of the store: until then the names are still there for it to take, and a record that
    named them would read as a take that failed."""
    import sys

    from src.monitoring import session_history

    monkeypatch.delitem(sys.modules, "src.database.connect", raising=False)
    monkeypatch.setenv("OO_DB_PASSPHRASE", PASS)
    assert session_history._boot_env_take() == {"store_imported": False, "still_in_environment": None, "take_failed": None}


def test_the_ledger_boot_record_carries_env_take_and_so_does_boots_json(tmp_path, monkeypatch):
    """MUTATION TARGET: ``"env_take"`` in ``record_boot`` and in ``boots._BOOT_FIELDS`` (either can go with every other test green, and a
    failed take then reads as a clean one in the bundle)."""
    from src.monitoring import boots, session_history, session_hwm

    monkeypatch.setenv("OO_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("OO_SESSION_LIVENESS", "0")
    session_history._reset_for_tests()
    session_hwm.reset_for_tests()
    try:
        rec = session_history.record_boot(None)
        assert set(rec["env_take"]) >= {"still_in_environment", "take_failed"}
        on_disk = [r for r in session_history.read_records() if r["kind"] == "boot"][-1]
        assert on_disk["env_take"] == rec["env_take"]
        member = boots.diagnostics_member()
        assert member["boots"][-1]["env_take"] == rec["env_take"]
    finally:
        session_history._reset_for_tests()
        session_hwm.reset_for_tests()


_FAILED_TAKE_CHILD = """
import os, sys
sys.modules['src.monitoring.secret_scrub'] = None          # the import inside connect.py fails
from src.database import connect
assert connect._TAKE_FAILED == 'ModuleNotFoundError', connect._TAKE_FAILED
assert os.environ.get('OO_DB_PASSPHRASE') == {passphrase!r}, 'a failed take leaves it where it was'
del sys.modules['src.monitoring.secret_scrub']
from src.monitoring import session_history
got = session_history._boot_env_take()
assert got == {{'store_imported': True, 'still_in_environment': ['OO_DB_PASSPHRASE', 'OO_KEY_PASSPHRASE'], 'take_failed': ['ModuleNotFoundError']}}, got
assert {passphrase!r} not in repr(got)
print('ok')
"""


def test_a_failed_import_of_the_take_leaves_a_record_end_to_end(tmp_path):
    """MUTATION TARGET: the record of the failure in ``connect.py`` (it was a bare suppress: the passphrase stayed in the environment with
    no trace). A real process, with the scrub module's import made to fail."""
    proc = _run(_FAILED_TAKE_CHILD.format(passphrase=PASS), tmp_path)
    assert proc.returncode == 0 and proc.stdout.strip() == "ok", proc.stderr[-1500:]


_FORKSERVER_ONLY = """
{prelude}
import os
def _environ_of(pid):
    # A process in the middle of its exec has an empty environment: read until it has one (PATH is always passed), so "clean" is never
    # the answer for a process that was read too early. Read only once it HAS exec'd (its command line is no longer this process's):
    # between fork and exec /proc shows this process's own start-time environment, which held the passphrase, so a slow runner read
    # it there and reported the passphrase in a process that never had it (seen once on CI, #2695).
    import time
    own = open('/proc/self/cmdline', 'rb').read()
    data = b''
    for _ in range(200):
        if open(f'/proc/{{pid}}/cmdline', 'rb').read() not in (b'', own):
            data = open(f'/proc/{{pid}}/environ', 'rb').read()
            if b'PATH=' in data:
                break
        time.sleep(0.05)
    assert b'PATH=' in data, 'the environment never appeared'
    return data
from src.database import connect
from multiprocessing import forkserver
forkserver.ensure_running()
fpid = forkserver._forkserver._forkserver_pid
environ = _environ_of(fpid)
print('forkserver-holds-it' if b'PASSPHRASE' in environ or {passphrase!r}.encode() in environ else 'forkserver-clean')
"""


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="reads /proc/<pid>/environ")
def test_the_forkserver_check_has_a_control_of_its_own(tmp_path):
    """The forkserver's environment is read the same way with the take REPLACED (the control: it must say the forkserver holds the
    passphrase), and with it in place (it must say clean): so the forkserver lines of ``_CHILD`` cannot pass by reading nothing."""
    control = _run(
        _FORKSERVER_ONLY.format(prelude="from src.monitoring import secret_scrub as S\nS.take_from_environment = lambda *a, **k: None", passphrase=PASS),
        tmp_path,
    )
    assert control.returncode == 0 and control.stdout.strip() == "forkserver-holds-it", control.stderr[-1500:]
    real = _run(_FORKSERVER_ONLY.format(prelude="", passphrase=PASS), tmp_path)
    assert real.returncode == 0 and real.stdout.strip() == "forkserver-clean", real.stderr[-1500:]


_LIFESPAN_CHILD = """
import asyncio, sys
from src.monitoring import secret_scrub as S
def refuse(*a, **k):
    raise PermissionError('text that must never be recorded')
S.take_from_environment = refuse
from src.api import main
assert 'src.database.connect' not in sys.modules, 'importing the app opened the store'
async def go():
    async with main.lifespan(main.app):
        from src.monitoring import session_history
        boot = [r for r in session_history.read_records() if r['kind'] == 'boot'][-1]
        got = boot['env_take']
        assert got == {{'store_imported': True, 'still_in_environment': ['OO_DB_PASSPHRASE', 'OO_KEY_PASSPHRASE'], 'take_failed': ['PermissionError']}}, got
        assert 'must never be recorded' not in repr(boot) and {passphrase!r} not in repr(boot)
asyncio.run(go())
print('ok')
"""


def test_the_take_comes_before_the_boot_record_on_a_server_started_by_uvicorn(tmp_path):
    """A server not started by ``_serve`` (``python -m uvicorn src.api.main:app``, or ``serve`` with OO_AUTOSEED=0) writes its boot
    record from the lifespan: importing the app takes nothing (the store is not imported), the lifespan's import does, a take that
    failed is read back from the ledger by its class, and the engine's text is not in the record. MUTATION TARGET: the import of
    ``connect`` in ``lifespan`` (without it the record says the store is not imported and the passphrases stay in the environment)."""
    proc = _run(
        _LIFESPAN_CHILD.format(passphrase=PASS), tmp_path,
        OO_DB_PLAINTEXT="1", OO_NO_SCHEDULER="1", OO_AUTOSEED="0", OO_SESSION_LIVENESS="0",
    )
    assert proc.returncode == 0 and proc.stdout.strip().endswith("ok"), (proc.stdout + proc.stderr)[-1500:]


_IMPORT_OPENS_NOTHING = """
import hashlib, os, sys, subprocess
db = os.path.join(os.environ['OO_DATA_DIR'], 'open_omniscience.db')
os.makedirs(os.environ['OO_DATA_DIR'], exist_ok=True)
no_store = os.environ.get('OO_TEST_NO_STORE') == '1'
if not no_store:
    subprocess.run([sys.executable, '-c',
        "import sqlite3,os,sys\\nc=sqlite3.connect(sys.argv[1])\\nc.execute('PRAGMA journal_mode=WAL')\\nc.execute('CREATE TABLE t(x)')\\n"
        "c.executemany('INSERT INTO t VALUES(?)',[(i,) for i in range(4000)])\\nc.commit()\\nos._exit(0)\\n", db], check=True)
    digest = hashlib.sha256(open(db + '-wal', 'rb').read()).hexdigest()
starts = []
def refuse(name):
    def fn(*a, **k):
        starts.append(name)
        raise RuntimeError('a process start at import: ' + name)
    return fn
class _RefusedPopen(subprocess.Popen):
    # A class, not a function: asyncio on Windows SUBCLASSES subprocess.Popen at import (windows_utils), and a function there
    # failed the import itself (row 166, run 44459679795: "function() argument 'code' must be code, not str"). Building one refuses.
    def __init__(self, *a, **k):
        refuse('subprocess.Popen')()
subprocess.Popen = _RefusedPopen
for attr in ('fork', 'posix_spawn', 'posix_spawnp', 'execve', 'execv', 'execvp', 'execvpe', 'execl', 'execle', 'execlp', 'execlpe',
             'spawnv', 'spawnve', 'spawnvp', 'spawnvpe', 'spawnl', 'spawnle', 'spawnlp', 'spawnlpe', 'system', 'popen'):
    if hasattr(os, attr):
        setattr(os, attr, refuse('os.' + attr))
try:
    import _posixsubprocess  # POSIX only: Windows starts a process another way, and the Popen stub above covers it
except ImportError:
    _posixsubprocess = None
if _posixsubprocess is not None:
    _posixsubprocess.fork_exec = refuse('_posixsubprocess.fork_exec')
from src.api import main
assert not starts, starts
assert 'src.database.connect' not in sys.modules, 'importing the app opened the store'
if no_store:
    assert os.listdir(os.environ['OO_DATA_DIR']) == [], os.listdir(os.environ['OO_DATA_DIR'])
else:
    assert os.path.exists(db + '-wal') and hashlib.sha256(open(db + '-wal', 'rb').read()).hexdigest() == digest, 'the leftover -wal was touched'
print('ok')
"""


@pytest.mark.parametrize(
    "env", [{}, {"OO_DB_PLAINTEXT": "1"}, {"OO_TEST_NO_STORE": "1"}],
    ids=["passphrase-set", "plaintext", "key-set-and-no-store-file"],
)
def test_importing_the_app_opens_no_store_starts_no_process_and_leaves_the_boot_wal_alone(tmp_path, env):
    """The boot reading of the ``-wal`` (S0.1) is taken before any connection can exist, and closing the last connection deletes a
    leftover one: importing ``src.api.main`` used to build two wiki clients whose guarded session read the settings store
    (``kv_store._open`` -> ``connect``). The leftover is compared by its bytes (a checkpoint plus one write leaves the same size);
    with a key set and no store file nothing may appear (a read-write open with a key creates an encrypted store); and no process
    is started at import (``Popen``, ``fork_exec``, ``fork``, ``posix_spawn*``, ``exec*``, ``spawn*``, ``system`` and ``popen`` are
    made to fail: the one process start reachable at import is ``data_volume``'s ``execve``, which runs this program again and is not
    a child). THE THREE ASSERTIONS GUARD DIFFERENT THINGS: the settings read now opens the store read-only, so it is the
    ``sys.modules`` assertion that catches an eager client (a read-only open of the store would leave the bytes and the directory
    as they were), and the digest and the directory listing guard any other open of the store.
    MUTATION TARGET: the lazy ``session`` of the two wiki clients (either, built at import, fails this)."""
    proc = _run(_IMPORT_OPENS_NOTHING, tmp_path, **env)
    assert proc.returncode == 0 and proc.stdout.strip().endswith("ok"), (proc.stdout + proc.stderr)[-1500:]
