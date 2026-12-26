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

A record also carries the identity and the place of the folder it was written into. The copy of a folder made while the app ran on it holds the records too: a wipe of the copy leaves
the server of the original alone.

Not covered, said so: a server that starts in the moment of the wipe, before its record is there (it finds the wipe's own file, :mod:`src.safety.wipe_marker`, opens nothing and
asks); and a server of an older version beside this one, which keeps no record here. The session records name one of those (0.7.0): it is ended when it has a file of this
folder open, and named otherwise. On macOS and Windows a record written before the computer's name was changed stays "cannot be told" and is named: another computer's looks
the same. On Linux the kernel's mark of the boot tells them apart.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import re
import stat
import time
from pathlib import Path
from typing import Any

from src.safety.process_owner import machine_tag, owner_record, record_state

_LOG = logging.getLogger(__name__)

#: One small file per running server: its process number, and a mark of its own, since two containers on one folder often give the app the same number.
FOLDER = ".oo_servers"
_MAX_BYTES = 4096
#: How long the wipe waits, in all, for the ended ones to be gone. A killed process closes its files within milliseconds; the erase asks again whether anything holds the store.
_GONE_WAIT_S = 1.0
_COMMAND = re.compile(r"(^|[\\/])open-omniscience(\.exe|-script\.pyw?)?$")
_SCRIPT = re.compile(r"(^|[\\/])src[\\/]api[\\/]main\.py$")
_PYTHON = re.compile(r"(^|[\\/])(python|pypy)[\d.]*w?t?(\.exe)?$", re.IGNORECASE)
_LAST_OPTION = re.compile(r"-[A-Za-z]*[mc]$|-$")  # "-m", "-c", and with other short options before it, "-um"
_UVICORN = re.compile(r"(^|[\\/])uvicorn(\.exe|-script\.pyw?)?$")


def _started_as_this_app(argv: list[str]) -> bool:
    """The three ways this app's server is started: ``python -m src.api.main``, ``uvicorn src.api.main:app``, the installed ``open-omniscience`` command (which the
    system may run as ``python …/open-omniscience``). Read by position: an editor or a copy tool that was only GIVEN such a name is not one."""
    if not argv:
        return False
    if _COMMAND.search(argv[0]):
        return True
    program, rest = argv[0], [part for arg in argv[1:] for part in (("-m", arg[2:]) if arg.startswith("-m") and arg != "-m" else (arg,))]
    if _PYTHON.search(program):
        while rest and rest[0].startswith("-") and not _LAST_OPTION.match(rest[0]):  # the interpreter's own options; three of them take a value
            rest = rest[2 if rest[0] in ("-X", "-W", "--check-hash-based-pycs") else 1:]
        if rest and rest[0].startswith("-") and rest[0].endswith("m"):
            program, rest = (rest[1:2] or [""])[0], rest[2:]
            if program == "src.api.main":
                return True
        elif rest:
            program, rest = rest[0], rest[1:]
            if _COMMAND.search(program) or _SCRIPT.search(program):
                return True
    return bool(_UVICORN.search(program)) and "src.api.main:app" in rest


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


def _place(base: Path) -> str:
    """Where ``base`` is, as a hash: a record says nothing of the person's folder names. The same folder can come back with another device number (a network share, a remounted
    drive); a copy has another place AND another identity."""
    return hashlib.sha256(os.path.normcase(os.path.realpath(base)).encode("utf-8", "surrogatepass")).hexdigest()[:32]


def _read(p: Path, limit: int) -> Any:
    """The JSON of a regular file; ``None`` for anything else. Never waits: a pipe of that name would hold the wipe before its first erased byte."""
    try:
        fd = os.open(p, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOCTTY", 0) | getattr(os, "O_BINARY", 0))
        try:
            return json.loads(os.read(fd, limit)) if stat.S_ISREG(os.fstat(fd).st_mode) else None
        finally:
            os.close(fd)
    except (OSError, ValueError, RecursionError):
        return None


def _number(p: Path) -> str:
    """The process number a record's file name starts with."""
    return p.stem.partition("-")[0]


def _write(p: Path, record: dict[str, Any]) -> None:
    """A new file of that name, never through what is there: a link's target, or a file with a second name, may be anything of the person's."""
    p.unlink(missing_ok=True)
    fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0), 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(json.dumps(record).encode())


def _own_name(record: dict[str, Any]) -> str:
    said = json.dumps({k: v for k, v in record.items() if k != "started" or "ticks" not in record}, sort_keys=True)  # "started" moves with the wall clock
    return f"{record['pid']}-{hashlib.sha256(said.encode('utf-8', 'surrogatepass')).hexdigest()[:12]}.json"


def _names_nobody(record: Any, p: Path) -> bool:
    """A record that says nothing (a power cut while it was written), whose number no process here has."""
    import psutil

    return not (isinstance(record, dict) and "pid" in record) and not ((pid := _number(p)).isdigit() and len(pid) < 10 and psutil.pid_exists(int(pid)))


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
            _write(folder / _own_name(mine), mine | {"folder": _identity(folder.parent), "place": _place(folder.parent)})
    except Exception as exc:  # noqa: BLE001 - never blocks a start
        _LOG.warning("this server could not be recorded in the data folder (%s): an emergency wipe from another copy of the app would not find it", type(exc).__name__)


def unregister() -> None:
    """The other end. Never raises."""
    try:
        folder = _folder()
        for p, record in _records(folder) if folder is not None else []:
            if is_this_process(record):  # never by its number alone: another container's server may have the same
                p.unlink(missing_ok=True)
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
        if name.endswith(".json") and not p.is_symlink() and p.is_file():
            out.append((p, _read(p, _MAX_BYTES)))
    return out


def _named(record: Any, p: Path) -> str:
    """How a record that cannot be ended is said: its process number, and its computer when that is another one. Printable, and short: a record is only a file."""
    import platform

    got = record if isinstance(record, dict) else {}
    pid = got.get("pid") if isinstance(got.get("pid"), int) else _number(p)
    host = got.get("host")
    text = f"{pid} ({host})" if isinstance(host, str) and host != platform.node() else str(pid)
    return "".join(c for c in text if c.isprintable())[:80]


def _sentinel(base: Path) -> Any:
    """The mark of the server that holds the session records (row 1336): the one record a server of 0.7.0, which keeps none in :data:`FOLDER`, leaves."""
    got = _read(base / "session_state.json", 1 << 20)
    return got.get("owner") if isinstance(got, dict) else None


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


def any_running(base: Path) -> bool:
    """Whether one certainly does."""
    machine = machine_tag()
    return any(record_state(r, machine=machine) == "alive" for _p, r in _records(base / FOLDER))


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
                if not is_this_process(record):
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
    return here is not None and record["folder"] != here and record.get("place") != _place(base) and record_state(record, machine=machine_tag()) == "alive"


def _uses(pid: int, base: Path) -> bool:
    """Whether that process has a file of ``base`` open. Where it cannot be seen: no; nor on Windows, where the question itself can hang."""
    import psutil

    if os.name == "nt":
        return False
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


def is_this_app(pid: int) -> bool:
    """Whether that process was started as this app. One that cannot be read is not said to be."""
    import psutil

    try:
        return _started_as_this_app(psutil.Process(pid).cmdline())
    except (psutil.Error, OSError):
        return False


def is_this_process(record: Any) -> bool:
    mine = owner_record()
    if not isinstance(record, dict) or record.get("pid") != mine.get("pid"):
        return False
    if "ticks" in mine and "ticks" in record:  # the same boot and the same process table: this computer, whatever its name is now
        return all(record.get(k) == mine[k] for k in ("ticks", "boot_id", "pidns"))
    return record.get("started") == mine.get("started") and record.get("host", mine.get("host")) == mine.get("host")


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
        if not _started_as_this_app(server.cmdline()):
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
