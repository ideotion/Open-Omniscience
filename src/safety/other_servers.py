"""Row 1493: the other servers of this app on the same data folder, which an emergency wipe ends first.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Several servers may share one data folder (R176). What refuses every write after a wipe is in the memory of the process that wiped (R802), so a second server knew nothing
of it: its next request made the folder and an empty library again, beside a wipe that had said "removed". So every server puts its own record (process number, start time:
:mod:`src.safety.process_owner`) in :data:`FOLDER`, and a wipe, before its first erased byte, ends every other one with a hard kill. A stop they could finish in their own
time would write into the store.

Ended is only a process that has the number AND the start time of its record and was started as this app. A record is a file, and anyone who can write into the folder can
write one: it never gets any other program killed. What cannot be ended (another user's, another machine's or container's on a shared folder, one that cannot be told) is
named in the report, which then never says that the wipe was clean.

A record also carries the identity of the folder it was written into. The copy of a folder made while the app ran on it holds the records too: a wipe of the copy leaves
the server of the original alone.

Not covered, said so: a server that starts in the moment of the wipe, before its record is there (it finds the wipe's own file, :mod:`src.safety.wipe_marker`, opens nothing and
asks); and a server of an older version beside this one, which keeps no record here. The session records name one of those (0.7.0): it is ended when it has a file of this
folder open, and named otherwise. A record written before the computer's name was changed stays "cannot be told" and is named: another computer's looks the same.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import time
from pathlib import Path
from typing import Any

from src.safety.process_owner import machine_tag, owner_record, record_state

_LOG = logging.getLogger(__name__)

#: One small file per running server, named by its process number.
FOLDER = ".oo_servers"
_MAX_BYTES = 4096
#: How long the wipe waits, in all, for the ended ones to be gone. A killed process closes its files within milliseconds; the erase asks again whether anything holds the store.
_GONE_WAIT_S = 1.0
#: How this app's server is started: ``python -m src.api.main``, ``uvicorn src.api.main:app``, the installed ``open-omniscience`` command.
_OURS = re.compile(r"(^|[\\/])open-omniscience(\.exe|-script\.pyw?)?$|(^|[\\/.])src[\\/.]api[\\/.]main(\.py|:app)?$")


def _folder() -> Path | None:
    from src.paths import data_dir_path, erased_folder_of

    base = data_dir_path()
    return None if erased_folder_of(base) or not base.is_dir() or (base / FOLDER).is_symlink() else base / FOLDER


def _identity(base: Path) -> list[int] | None:
    """Which folder ``base`` is, whatever its name: a copy is another one. ``None`` where it cannot be read."""
    try:
        st = os.stat(base)
    except OSError:
        return None
    return [st.st_dev, st.st_ino]


def _write(p: Path, record: dict[str, Any]) -> None:
    """A new file of that name, never through what is there: a link's target, or a file with a second name, may be anything of the person's."""
    p.unlink(missing_ok=True)
    fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0), 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(json.dumps(record).encode())


def _names_nobody(record: Any, p: Path) -> bool:
    """A record that says nothing (a power cut while it was written), whose number no process here has."""
    import psutil

    return not (isinstance(record, dict) and "pid" in record) and not (p.stem.isdigit() and len(p.stem) < 10 and psutil.pid_exists(int(p.stem)))


def register() -> None:
    """Say that this server runs on the data folder, and drop the records of those that are gone. Never raises."""
    try:
        folder = _folder()
        if folder is None:
            return
        folder.mkdir(mode=0o700, exist_ok=True)
        machine = machine_tag()
        for p, record in _records(folder):
            if record_state(record, machine=machine) == "dead" or _names_nobody(record, p):
                p.unlink(missing_ok=True)
        if mine := owner_record():  # {} where this process cannot be read: a record without it would stay "cannot be told" for ever
            _write(folder / f"{os.getpid()}.json", mine | {"folder": _identity(folder.parent)})
    except Exception as exc:  # noqa: BLE001 - never blocks a start
        _LOG.warning("this server could not be recorded in the data folder (%s): an emergency wipe from another copy of the app would not find it", type(exc).__name__)


def unregister() -> None:
    """The other end. Never raises."""
    try:
        folder = _folder()
        if folder is not None:
            (folder / f"{os.getpid()}.json").unlink(missing_ok=True)
    except Exception:  # noqa: BLE001 - a record left behind is read as dead  # nosec B110
        pass


def _records(folder: Path) -> list[tuple[Path, Any]]:
    out: list[tuple[Path, Any]] = []
    try:
        names = sorted(os.listdir(folder))
    except OSError:
        return out
    for name in names:
        p = folder / name
        if not name.endswith(".json") or p.is_symlink() or not p.is_file():
            continue
        try:
            with p.open("rb") as f:
                record = json.loads(f.read(_MAX_BYTES))
        except (OSError, ValueError, RecursionError):
            record = None
        out.append((p, record))
    return out


def _named(record: Any, p: Path) -> str:
    """How a record that cannot be ended is said: its process number, and its computer when that is another one. Printable, and short: a record is only a file."""
    import platform

    got = record if isinstance(record, dict) else {}
    pid = got.get("pid") if isinstance(got.get("pid"), int) else p.stem
    host = got.get("host")
    text = f"{pid} ({host})" if isinstance(host, str) and host != platform.node() else str(pid)
    return "".join(c for c in text if c.isprintable())[:80]


def _sentinel(base: Path) -> Any:
    """The mark of the server that holds the session records (row 1336): the one record a server of 0.7.0, which keeps none in :data:`FOLDER`, leaves."""
    try:
        with (base / "session_state.json").open("rb") as f:
            return json.loads(f.read(1 << 20)).get("owner")
    except (OSError, ValueError, RecursionError, AttributeError):
        return None


def left_sentence(report: dict[str, Any]) -> str:
    """The command line's words for the ones a wipe could not end; empty when there is none."""
    left = (report.get("other_servers") or {}).get("left")
    if not left:
        return ""
    return (f"THE ERASE MAY BE INCOMPLETE: another copy of the app may still be running on this data folder (process {', '.join(left)}). "
            "Close it, then run the wipe again.")


def any_left(base: Path) -> bool:
    """Whether a server of the app may still run on ``base``: one that does, or one that cannot be told."""
    machine = machine_tag()
    return any(record_state(r, machine=machine) != "dead" and not _of_another_folder(r, base) for _p, r in _records(base / FOLDER))


def end_others(base: Path) -> dict[str, Any]:
    """End every other server of this app on ``base``, at once: ``{"ended": count, "left": [names]}``. Never raises, and never waits more than :data:`_GONE_WAIT_S`."""
    left: list[str] = []
    try:
        records = _records(base / FOLDER)
        records = [(p, r) for p, r in records if not _of_another_folder(r, base)]
        sentinel = _sentinel(base)
        if record_state(sentinel) == "alive" and not any(isinstance(r, dict) and r.get("pid") == sentinel["pid"] for _p, r in records):
            records.append((base / "session_state.json", sentinel))
        servers: list[Any] = []
        started: list[Any] = []
        for p, record in records:
            try:
                if not _is_this_process(record):
                    if record is sentinel and not _uses(int(sentinel["pid"]), base):
                        raise PermissionError("nothing shows that it runs on this folder")
                    server, its = _end(record)
                    servers += server
                    started += its
            except Exception as exc:  # noqa: BLE001 - named, and the next one is tried
                _LOG.warning("another copy of the app on this data folder could not be ended (%s)", type(exc).__name__)
                left.append(_named(record, p))
        if servers:
            still = _still_there([*servers, *started])
            left += [str(q.pid) for q in still]
            _LOG.warning("the emergency wipe ended the %d other server(s) of this app on the data folder", len(servers))
            return {"ended": len([q for q in servers if q not in still]), "left": left}
        return {"ended": 0, "left": left}
    except Exception as exc:  # noqa: BLE001 - never stops the wipe
        _LOG.warning("the other copies of the app on this data folder could not be looked up (%s)", type(exc).__name__)
        return {"ended": 0, "left": [*left, "?"]}


def _of_another_folder(record: Any, base: Path) -> bool:
    """A live process of THIS computer whose record was written into another folder: the record came here with a copy of that folder."""
    if not isinstance(record, dict) or not isinstance(record.get("folder"), list):
        return False
    here = _identity(base)
    return here is not None and record["folder"] != here and record_state(record, machine=machine_tag()) == "alive"


def _uses(pid: int, base: Path) -> bool:
    """Whether that process has a file of ``base`` open. Where it cannot be seen: no."""
    import psutil

    try:
        real = os.path.realpath(base)
        return any(os.path.realpath(f.path).startswith(real + os.sep) for f in psutil.Process(pid).open_files())
    except (psutil.Error, OSError):
        return False


def _still_there(ended: list[Any]) -> list[Any]:
    """Which of ``ended`` are still running after at most :data:`_GONE_WAIT_S`. One its parent has not collected yet (a zombie) holds nothing any more."""
    import psutil

    def runs(process: Any) -> bool:
        try:
            return bool(process.is_running() and process.status() != psutil.STATUS_ZOMBIE)
        except psutil.NoSuchProcess:
            return False
        except psutil.Error:
            return True

    until = time.monotonic() + _GONE_WAIT_S
    while (still := [p for p in ended if runs(p)]) and time.monotonic() < until:
        time.sleep(0.01)
    return still


def _is_this_process(record: Any) -> bool:
    mine = owner_record()
    if not isinstance(record, dict) or record.get("pid") != mine.get("pid"):
        return False
    key = "ticks" if "ticks" in mine and "ticks" in record else "started"
    return record.get(key) == mine.get(key) and record.get("pidns") == mine.get("pidns") and record.get("host", mine.get("host")) == mine.get("host")


def _end(record: Any) -> tuple[list[Any], list[Any]]:
    """Kill the recorded server and what it started; both, for the wait. Nothing for one that is gone. Raises when it is not one of ours, cannot be told or may not be
    ended."""
    import psutil

    machine = machine_tag()
    state = record_state(record, machine=machine)
    if state == "dead":
        return [], []
    if state != "alive":
        raise PermissionError("it cannot be told whose process this is")
    try:
        server = psutil.Process(int(record["pid"]))
        if not any(_OURS.search(arg) for arg in server.cmdline()[:8]):
            raise PermissionError("not started as this app")
        if record_state(record, machine=machine) != "alive":  # once more, with the process in hand: psutil refuses a number that has gone to a later process
            return [], []
        its: list[Any] = []
        with contextlib.suppress(psutil.Error):
            its = server.children(recursive=True)
        server.kill()
    except psutil.NoSuchProcess:
        return [], []
    for child in its:
        with contextlib.suppress(psutil.Error):
            child.kill()
    return [server], its
