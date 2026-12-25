"""
Which process the data folder's session records belong to (row 1336).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Several servers may share one data folder (R176), but there is one ``session_state.json``, one session ledger with one liveness file and one set of memory marks, and
they tell the next start how the last session ended. A second start used to take them over: it closed the RUNNING session in the ledger as an unclean end, put its own
pid in the sentinel and, once it found the port taken, stamped it "clean" on its way out. A crash of the real server then read as a clean end.

Now a start CLAIMS the sentinel first (:func:`claim`): under the file's cross-process lock it reads whose it is and, unless that process is alive and running, writes its
own mark there. Where it is alive and running, this process keeps its hands off every session record for its whole life (:func:`other_session` answers who has them).

* A session that is CLOSING (its sentinel is past ``running``) does not hold the claim: a start right after the power button is the ordinary case, and the new session is the
  one to record. The start first gives the old one time to finish (:func:`arrive`), so that its own end is on record; one that takes longer finds the sentinel is no longer its
  own and leaves it (:func:`may_write`), and its import and run journals are read as ended with it (:func:`runs_elsewhere`).
* "Already running" is said only while that server's port is OPEN (:func:`_listens`). A server that was told to stop keeps the state ``running``, with its port closed, until
  the requests under way are done, and one that is starting has not opened its port yet: a start on the same address waits for either, and after :data:`PATIENCE_S` in all
  starts all the same. The port is looked up in the computer's own list of open ports, never asked: a connect goes through the native-call record
  (:mod:`src.monitoring.native_inflight`), which is the running server's until the claim, and a server on a network address may not be asked at all.
* Only a process that is provably alive holds the claim. No mark (an older version wrote the file), another machine or container, an unreadable one: taken over, as before.
* STATED LIMITS: a server that starts beside a running one keeps no session record of its own, even after the first one ends (on another address, or on the same one when
  the first has neither answered nor ended after :data:`PATIENCE_S`); and two servers in two containers, which cannot see
  each other's processes, still share the records as they did.
"""

from __future__ import annotations

import ipaddress
import json
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from src.safety.file_lock import atomic_replace, file_lock
from src.safety.process_owner import is_alive, own_mark

#: The one state in which a live process holds the claim; anything later is a teardown under way.
RUNNING = "running"

#: How long a start waits, in all, for a server on its address to open its port or to end. A stop waits up to 30 s for requests under way and up to 15 s for the store's opening.
PATIENCE_S = 50.0
_LOOK_EVERY_S = 0.25
#: Row 1492: how long a start, or a change of the sentinel, waits for the file's lock. Every holder in this app lets go within milliseconds; past this another program holds
#: it, or a server that is stopped in the middle, and the session goes on without its record rather than never starting or never ending.
LOCK_PATIENCE_S = 10.0

#: What :func:`claim` found, until ``record_session_start`` picks it up: ``(folder's sentinel path, the previous sentinel, this server's host, its port)``.
_PENDING: tuple[str, dict[str, Any] | None, str | None, int | None] | None = None
_OTHER: dict[str, Any] | None = None
#: This server's address, kept for a claim made later (:func:`take`), when the session that held the records has ended meanwhile.
_ADDRESS: tuple[str | None, int | None] = (None, None)
#: This process's own mark, as :func:`claim` wrote it into the sentinel; ``None`` before that. Kept, not read again: the start time a process reads for itself moves with
#: a corrected clock where the system keeps no start count (macOS), and the end of the session must still find its own record.
_MINE: dict[str, Any] | None = None
#: The mark of the session this one took the records over from while it was still closing.
_CLOSING: Any = None


def other_session() -> dict[str, Any] | None:
    """The running session that holds this data folder's session records (``pid``, ``host``, ``port``, ``started_at``), or ``None`` when they are this process's."""
    return _OTHER


def may_write(state: dict[str, Any] | None) -> bool:
    """Whether this process may rewrite the sentinel it just read as ``state``: not when another session holds the records, and not once a later session has claimed them
    while this one was closing, also when that later one has been killed since: its record is how the next start learns of it."""
    if _OTHER is not None:
        return False
    owner = (state or {}).get("owner")
    return not is_alive(owner) and (_MINE is None or owner is None or _same(owner, _MINE))


def _read(path: Path) -> dict[str, Any] | None:
    try:
        got = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):  # RecursionError: a damaged file nested thousands deep
        return None
    return got if isinstance(got, dict) else None


def _same(one: Any, other: Any) -> bool:
    """Whether two marks name the same process: the pid and, where both carry it, the kernel's start count, which a corrected clock does not move as it does the time."""
    if not (isinstance(one, dict) and isinstance(other, dict)) or one.get("pid") != other.get("pid"):
        return False
    key = "ticks" if one.get("ticks") is not None and other.get("ticks") is not None else "started"
    return bool(one.get(key) == other.get(key))


def runs_elsewhere(owner: Any) -> bool:
    """Whether the run marked ``owner`` belongs to another server that is going on with it: alive, and not the closing session this one followed."""
    return is_alive(owner) and not _same(owner, _CLOSING)


def _held(state: dict[str, Any] | None) -> bool:
    """Whether ``state`` is the sentinel of another live session that is not closing."""
    return state is not None and bool(state.get("claimed") or state.get("state") == RUNNING) and is_alive(state.get("owner"))


def _described(state: dict[str, Any]) -> dict[str, Any]:
    return {"pid": state["owner"]["pid"], "host": state.get("host"), "port": state.get("port"), "started_at": state.get("started_at")}


def _address(text: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        return ipaddress.ip_address(text)
    except ValueError:
        return None  # a name


def _listens(pid: int, host: str, port: int) -> bool:
    """Whether process ``pid`` has a listening TCP port ``port``, read from the system's own tables: no connection is made and no name is looked up.

    Linux hides the open files of a process that forbids core dumps (:mod:`src.monitoring.core_guard`) from every other process, its own user's included; there the
    computer-wide list is read, which names the port without its process, so there the address must be ``host`` too (any, where ``host`` is a name). ``False`` when neither
    can be read, or psutil cannot be loaded: the start then waits, and goes on."""
    try:
        import psutil
    except ImportError:
        return False
    try:
        try:
            process = psutil.Process(pid)
            found = getattr(process, "net_connections", None) or process.connections  # the name before psutil 6
            open_ports = found(kind="tcp")
        except psutil.AccessDenied:
            wanted = _address(host)
            open_ports = [
                c
                for c in psutil.net_connections(kind="tcp")
                if c.pid in (None, pid) and c.laddr and (wanted is None or (at := _address(c.laddr.ip)) is None or at == wanted or at.is_unspecified)
            ]
        return any(c.status == psutil.CONN_LISTEN and c.laddr and c.laddr.port == port for c in open_ports)
    except (psutil.Error, OSError, RuntimeError, ValueError, TypeError):  # a system table psutil cannot parse, a mark whose pid is no number
        return False


def arrive(path: Path, host: str, port: int, *, until: float, say: Callable[[str], None]) -> dict[str, Any] | None:
    """What a server about to start on ``host``:``port`` does first: the session already SERVING that address, or ``None`` when this one is to start.

    Waits, until ``time.monotonic()`` reaches ``until``, while the session on record is closing, or is this address's with its port not open (starting, or finishing its
    last requests), and says so."""
    said = False
    while True:
        state = _read(path)
        if state is None or not is_alive(state.get("owner")):
            return None
        if _held(state):
            if (state.get("host"), state.get("port")) != (host, port) or port == 0:  # 0: the system gives each server a port of its own
                return None  # a second server on this folder (R176)
            if _listens(state["owner"]["pid"], host, port):
                return _described(state)
        if time.monotonic() >= until:
            return None
        if not said:
            said = True
            say(f"Open Omniscience (process {state['owner']['pid']}) is starting or closing. Waiting for it, for up to {PATIENCE_S:.0f} seconds.")
        time.sleep(_LOOK_EVERY_S)


def claim(path: Path, *, host: str | None = None, port: int | None = None) -> dict[str, Any] | None:
    """Claim the sentinel at ``path`` for this process. Returns the running session that already holds it, or ``None`` when this process has it now.

    ``claimed`` marks a sentinel whose other fields still describe the PREVIOUS session (this one has not stamped its own yet), so a second start in between is
    turned away too, and a crash in between loses nothing the next start needs. Raises ``OSError`` when the mark cannot be written, or the file stays locked for
    :data:`LOCK_PATIENCE_S`."""
    global _PENDING, _OTHER, _CLOSING, _ADDRESS, _MINE
    _ADDRESS = (host, port)
    with file_lock(path, patience=LOCK_PATIENCE_S):
        state = _read(path)
        if state is not None and _held(state):
            _PENDING = None
            _OTHER = _described(state)
            return _OTHER
        owner = (state or {}).get("owner")
        _CLOSING = owner if is_alive(owner) else None
        _PENDING, _OTHER = (str(path), state if state and state.get("state") else None, host, port), None
        mark = own_mark()
        atomic_replace(path, json.dumps({**(state or {}), "owner": mark, "claimed": True, "host": host, "port": port}, indent=1), fsync=False)
        _MINE = mark
    return None


def take(path: Path) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """``(the previous session's sentinel, the fields that say this one is ours)`` for ``record_session_start``, claiming now if ``_serve`` did not (a server started
    another way, or whose folder another server held a moment ago). Check :func:`other_session` right after: when it answers, neither is to be used."""
    global _PENDING
    if _PENDING is None or _PENDING[0] != str(path):
        claim(path, host=_ADDRESS[0], port=_ADDRESS[1])
    _, prev, host, port = _PENDING if _PENDING is not None else ("", None, None, None)
    _PENDING = None
    return prev, {"owner": own_mark() if _MINE is None else _MINE, "host": host, "port": port}
