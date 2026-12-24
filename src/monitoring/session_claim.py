"""
Which process the data folder's session records belong to (row 1336).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Several servers may share one data folder (R176), but there is one ``session_state.json``, one session ledger with one liveness file and one set of memory marks, and
they tell the next start how the last session ended. A second start used to take them over: it closed the RUNNING session in the ledger as an unclean end, put its own
pid in the sentinel and, once it found the port taken, stamped it "clean" on its way out. A crash of the real server then read as a clean end.

Now a start CLAIMS the sentinel first (:func:`claim`): under the file's cross-process lock it reads whose it is and, unless that process is alive and running, writes its
own mark there. Where it is alive and running, this process keeps its hands off every session record for its whole life (:func:`other_session` answers who has them).

* A session that is CLOSING (its sentinel is past ``running``) does not hold the claim: a start right after the power button is the ordinary case, its listening socket is
  already closed, and the new session is the one to record. The old one then finds the sentinel is no longer its own and leaves it (:func:`may_write`).
* Only a process that is provably alive holds the claim. No mark (an older version wrote the file), another machine or container, an unreadable one: taken over, as before.
* STATED LIMITS: a second server on another port keeps no session record of its own, even after the first one ends; and two servers in two containers, which cannot see
  each other's processes, still share the records as they did.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from src.safety.file_lock import atomic_replace, file_lock
from src.safety.process_owner import is_alive, own_mark

#: The one state in which a live process holds the claim; anything later is a teardown under way.
RUNNING = "running"

#: What :func:`claim` found, until ``record_session_start`` picks it up: ``(folder's sentinel path, the previous sentinel)``.
_PENDING: tuple[str, dict[str, Any] | None] | None = None
_OTHER: dict[str, Any] | None = None


def other_session() -> dict[str, Any] | None:
    """The running session that holds this data folder's session records (``pid``, ``host``, ``port``, ``started_at``), or ``None`` when they are this process's."""
    return _OTHER


def may_write(state: dict[str, Any] | None) -> bool:
    """Whether this process may rewrite the sentinel it just read as ``state``: not when another session holds the records, and not once a later session has claimed them
    while this one was closing."""
    return _OTHER is None and not is_alive((state or {}).get("owner"))


def _read(path: Path) -> dict[str, Any] | None:
    try:
        got = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return got if isinstance(got, dict) else None


def claim(path: Path, *, host: str | None = None, port: int | None = None) -> dict[str, Any] | None:
    """Claim the sentinel at ``path`` for this process. Returns the running session that already holds it, or ``None`` when this process has it now.

    ``claimed`` marks a sentinel whose other fields still describe the PREVIOUS session (this one has not stamped its own yet), so a second start in between is
    turned away too, and a crash in between loses nothing the next start needs. Raises ``OSError`` when the mark cannot be written."""
    global _PENDING, _OTHER
    with file_lock(path):
        state = _read(path)
        owner = (state or {}).get("owner") or {}
        if state is not None and (state.get("claimed") or state.get("state") == RUNNING) and is_alive(owner):
            _PENDING = None
            _OTHER = {"pid": owner["pid"], "host": state.get("host"), "port": state.get("port"), "started_at": state.get("started_at")}
            return _OTHER
        _PENDING, _OTHER = (str(path), state if state and state.get("state") else None), None
        atomic_replace(path, json.dumps({**(state or {}), "owner": own_mark(), "claimed": True, "host": host, "port": port}, indent=1), fsync=False)
    return None


def take(path: Path) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """``(the previous session's sentinel, the fields that say this one is ours)`` for ``record_session_start``, claiming now if ``_serve`` did not (a server started
    another way, or whose folder another server held a moment ago). Check :func:`other_session` right after: when it answers, neither is to be used."""
    global _PENDING
    if _PENDING is None or _PENDING[0] != str(path):
        claim(path)
    prev = _PENDING[1] if _PENDING is not None else None
    _PENDING = None
    mine = _read(path) or {}
    return prev, {"owner": own_mark(), "host": mine.get("host"), "port": mine.get("port")}
