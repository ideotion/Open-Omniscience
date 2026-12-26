"""The temporary session (``--ephemeral``): the app on a data folder of its own that is erased when the session ends, however it ends (row 1392).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

BEFORE. Three documents said "RAM-only, wiped on exit". It was an ordinary temporary folder, on the disk of most systems, deleted without destroying a key. Closing the
terminal left the folder behind; a stop signal to the launcher left the folder AND a running server. The session's log went into the app's own log folder, and a
``DATABASE_URL`` in the environment sent the "throwaway" session to the person's own library.

NOW.

* **One folder** (:func:`_make`) holds the session's data folder, its log folder and :data:`MARK`, which says whose it is. Every variable that would lead the session
  anywhere else is taken out of its environment (:func:`_environment`). An emergency wipe pressed in the session reaches this folder only.
* **In memory where it fits** (:func:`_memory_folder`): on Linux, ``/dev/shm`` when it is a memory file system and has room. Otherwise the system's temporary folder, on the
  disk. The first line printed says which. In memory is not "never on disk": a computer that uses swap can write parts of its memory there, and the line says that too.
* **Every end erases it.** The launcher passes a stop signal and a closed terminal on to the server, waits for it, and runs the emergency wipe's own erase on the folder
  (:func:`src.safety.crypto_erase.quick_crypto_erase`: keys and first pages first). If the launcher itself is killed, the server notices within
  :data:`_LOOK_EVERY_S`, wipes and closes (:func:`watch_the_launcher`). What is left when both are killed at once, or the computer goes down, is erased by the next
  temporary session (:func:`sweep`): only a folder with this mark, this user's, private, and with nothing of its own running.
* **What is printed at the end is what was checked**: "erased" only when the folder is gone and the erase named nothing it fell short of.

STATED LIMITS. An overwrite does not reach what a solid-state drive keeps aside. Windows gives a closed console a few seconds: a session closed that way may be erased by the
next one. The browser's own
history and cache, and programs or AI models the session installs elsewhere, are outside the folder. A session of an older version left without a mark is never touched.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

_LOG = logging.getLogger(__name__)

PREFIX = "oo-ephemeral-"
#: In the session's folder: ``{"v": 1, "launcher": <process record>}``. Removed last.
MARK = "oo-ephemeral.json"
#: Tells the server which session it is; its value is the session's folder.
ENV_ROOT = "OO_EPHEMERAL_ROOT"
_LOOK_EVERY_S = 1.0
_SHM = Path("/dev/shm")  # nosec B108 # a memory file system, and a private folder is made in it
#: Room for a session's data above the free space at which collection pauses.
_ROOM_BYTES = 1024**3
#: In the session's data folder, so that the erase overwrites it with the rest: the temporary files of the server and of what it starts (a backup's working copy, a PDF's pages).
_TEMPORARY = ".oo_tmp"
#: What would lead the session out of its own folder: another database, the drive the first-launch step marked, another place for the figures.
_ELSEWHERE = ("DATABASE_URL", "OO_DATA_VOLUME_ID", "OO_COLUMNAR_DIR")


def _memory_folder() -> Path | None:
    """``/dev/shm`` when a session fits there: a memory file system, writable, with :data:`_ROOM_BYTES` above the space collection keeps free, and as much memory available."""
    if not sys.platform.startswith("linux"):
        return None
    try:
        kinds = [parts[2] for line in Path("/proc/self/mounts").read_text(encoding="utf-8").splitlines() if (parts := line.split())[1] == str(_SHM)]
        if not kinds or kinds[-1] != "tmpfs" or not os.access(_SHM, os.W_OK | os.X_OK):
            return None
        import psutil

        from src.scheduler.storage_guard import disk_reserve_bytes

        room = shutil.disk_usage(_SHM)
        needed = disk_reserve_bytes(room.total) + _ROOM_BYTES
        return _SHM if min(room.free, psutil.virtual_memory().available) >= needed else None
    except Exception as exc:  # noqa: BLE001 - not knowing is the disk, which is said
        _LOG.debug("the memory file system could not be looked at (%s)", type(exc).__name__)
        return None


def _make() -> tuple[Path, bool]:
    """The session's folder, private to this user, and whether it is in memory."""
    from src.safety.process_owner import owner_record

    memory = _memory_folder()
    root = Path(tempfile.mkdtemp(prefix=PREFIX, dir=memory))  # 0700
    (root / "data").mkdir(mode=0o700)
    (root / "data" / _TEMPORARY).mkdir(mode=0o700)
    (root / "logs").mkdir(mode=0o700)
    (root / MARK).write_text(json.dumps({"v": 1, "launcher": {k: v for k, v in owner_record().items() if k != "host"}}), encoding="utf-8")
    return root, memory is not None


def _environment(root: Path) -> dict[str, str]:
    from src.launch_env import without_data_location
    from src.monitoring.secret_scrub import taken_environment

    # a process that is this program again: the passphrases taken out of this environment at start are handed over by name
    env = {**without_data_location(os.environ), **taken_environment()}
    logs = str(root / "logs")
    temporary = dict.fromkeys(("TMPDIR", "TEMP", "TMP", "SQLITE_TMPDIR"), str(root / "data" / _TEMPORARY))
    return env | temporary | {"OO_DATA_DIR": str(root / "data"), "OO_AUDIT_DIR": logs, "OO_AUDIT_EARLIER_DIR": logs, "OO_EPHEMERAL": "0", ENV_ROOT: str(root)}


def _mark_of(root: Path) -> dict[str, Any]:
    """What ``root``'s mark says; ``{}`` when there is no such mark."""
    p = root / MARK
    try:
        if not stat.S_ISREG(os.lstat(p).st_mode):
            return {}
        with p.open("rb") as f:
            got = json.loads(f.read(4096))
        return got if isinstance(got, dict) and got.get("v") == 1 else {}
    except (OSError, ValueError, RecursionError):
        return {}


def _launcher_of(root: Path) -> Any:
    """The launcher's record in ``root``'s mark; ``None`` when there is no such mark."""
    return _mark_of(root).get("launcher")


def _say_erasing(root: Path, now: bool) -> None:
    """The mark says that an erase goes on: one that is cut has deleted files that the next one cannot reach any more. Never raises."""
    from src.utils.drive_flush import drive_flush

    said = _mark_of(root)
    if said and said.get("erasing", False) is not now:
        with contextlib.suppress(OSError):
            new = root / (MARK + ".new")
            new.unlink(missing_ok=True)
            with new.open("x", encoding="utf-8") as f:
                f.write(json.dumps(said | {"erasing": now}))
                f.flush()
                os.fsync(f.fileno())
                drive_flush(f.fileno())
            os.replace(new, root / MARK)  # never a half-written mark: a folder without one is never erased


def _is_ours(root: Path) -> bool:
    """A real folder, this user's and private: what :func:`_make` makes, and what nobody else can prepare."""
    try:
        st = os.lstat(root)
    except OSError:
        return False
    if not stat.S_ISDIR(st.st_mode) or not root.name.startswith(PREFIX):
        return False
    return os.name == "nt" or (st.st_uid == os.getuid() and not st.st_mode & 0o077)


def erase(root: Path) -> list[str]:
    """Erase the session in ``root`` and remove the folder; what it fell short of, in words (empty: all of it is gone). Never raises."""
    from src.safety import crypto_erase, other_servers, wipe_marker

    short: list[str] = []
    data, logs_dir = root / "data", root / "logs"
    attached = _attached(root)
    if links := [p for p in (data, logs_dir) if p.is_symlink() or p.is_junction()]:
        short += [f"{p} had been replaced by a link: what is behind it ({os.path.realpath(p)}) was left as it is" for p in links]
    elsewhere = attached | set(links)  # moved by the person to another place: the erase would enter it, since it enters the folder it is given
    if _mark_of(root).get("erasing") is True:
        short.append("an earlier erase of it was cut: files that one had deleted may not have been overwritten in full")
    _say_erasing(root, True)
    try:
        if data.is_dir() and data not in elsewhere:
            if wipe_marker.says_deleted(data) or wipe_marker.says_separate(data):  # an emergency wipe in the session was cut; nothing reaches that file any more
                short.append("a database of it was deleted by an emergency wipe that was cut, without being overwritten in full")
            left = other_servers.end_others(data)["left"]
            if left:
                short.append(f"another copy of the app may still be running on it (process {', '.join(left)})")
            report = crypto_erase.quick_crypto_erase(confirm=True, data_dir=data, audit_dir=logs_dir if logs_dir not in elsewhere else root / "no-logs")
            for key, words in (("partially_overwritten", "files only partly overwritten before they were deleted"), ("not_overwritten", "files deleted without being overwritten"),
                               ("unlisted_folders", "folders that could not be listed")):
                if report.get(key):
                    short.append(f"{words}: {report[key]}")
            holder = report.get("other_holder")
            if holder == "held":
                short.append("another program had its database open")
            elif holder == "unknown" and os.name == "posix":  # Windows never tells, so it would be said of every session there (docs/SECURITY.md)
                short.append("it could not be checked whether another program had its database open")
            store = report.get("plaintext_store")
            if store and (store.get("state") != "overwritten" or store.get("deleted") is not True):
                short.append("its unencrypted database was deleted without being overwritten in full" if store.get("deleted") else "its unencrypted database could not be deleted")
            for one in report.get("separate_stores") or []:  # row 1610: a database kept apart from it that was not encrypted
                if one.get("state") != "overwritten" or one.get("reason") or not one.get("deleted"):
                    short.append(f"{one.get('store')} was deleted without being overwritten in full" if one.get("deleted") else f"{one.get('store')} could not be deleted")
            segments = report.get("corpus_segments") or {}
            others = sum(sum((report.get(k) or {}).values()) for k in ("copies_partially_overwritten", "copies_not_overwritten"))
            others += sum(segments.get(k) or 0 for k in ("partially_overwritten", "not_overwritten", "left"))
            if others:
                short.append(f"database files not overwritten in full: {others}")
            logs = report.get("audit_logs") or {}
            if logs.get("removed_not_overwritten") or logs.get("left"):
                short.append("log files not overwritten or not deleted")
    except Exception as exc:  # noqa: BLE001 - the folder is removed all the same, and what is said is that
        _LOG.warning("the temporary session's erase stopped (%s)", type(exc).__name__)
        short.append("the overwrite stopped on an error")
    from src.paths import erase_owned

    with contextlib.suppress(OSError), erase_owned():
        if left_over := _overwrite_the_rest(root):
            short.append(f"other files in its folder deleted without being overwritten in full: {left_over}")
        _remove(root)
    if root.exists():
        _say_erasing(root, False)  # this one came to its end
    if attached:
        short.append(f"something attached inside its folder was left as it is ({', '.join(map(str, sorted(attached)))}): detach it before you remove {root}")
    elif root.exists():
        short.append(f"something is left in {root}: remove it by hand")
    return short


def _overwrite_the_rest(root: Path) -> int:
    """Overwrite every file the erase left because it is not the app's own: an export or a backup saved in this folder is the session's too. How many were not, in full."""
    from src.safety import crypto_erase

    missed, mounts = 0, _attached(root)
    for p, _at in crypto_erase._files_under([root], root, lambda _exc: None):  # follows no link
        if p != root / MARK and not p.is_symlink() and not any(m == p or m in p.parents for m in mounts):
            seen, overwritten, _gone = crypto_erase._shred(p, keyed=False)
            missed += seen and overwritten is not True
    return missed


def _attached(root: Path) -> frozenset[Path]:
    """The mounts below ``root``: another drive's, or another folder of the person's; the erase enters none (row 1326), and neither does what follows it."""
    from src.safety import crypto_erase

    found = set(crypto_erase._mounts_below(root))
    for top, dirs, _names in os.walk(root):  # macOS and Windows keep no table to read: there another drive is told by its device number
        found.update(Path(top, d) for d in dirs if os.path.ismount(os.path.join(top, d)))
        dirs[:] = [d for d in dirs if Path(top, d) not in found]
    return frozenset(found)


def _remove(root: Path) -> None:
    """Every entry, then the mark, then the folder. A frame of its own: no cleanup surrounds its loop (``src/utils/interrupts.py``)."""
    mounts = _attached(root)
    for entry in list(os.scandir(root)):
        if any(Path(entry.path) in (m, *m.parents) for m in mounts):
            continue  # its files are gone already, except the mount's own
        if entry.name != MARK:  # last: with it, the next temporary session can finish what this one could not
            if entry.is_dir(follow_symlinks=False):
                shutil.rmtree(entry.path, ignore_errors=True)
            else:
                os.unlink(entry.path)
    if os.listdir(root) == [MARK]:
        os.unlink(root / MARK)
        os.rmdir(root)


def sweep() -> list[tuple[Path, list[str]]]:
    """Erase what earlier sessions left: only a folder of this user's with the mark, whose launcher and servers are provably gone. One that cannot be told is left and
    named; one that runs is neither."""
    from src.safety import other_servers
    from src.safety.process_owner import machine_tag, record_state

    done = []
    for parent in dict.fromkeys((_SHM, Path(tempfile.gettempdir()))):
        try:
            found = sorted(parent.glob(PREFIX + "*"))
        except OSError:
            continue
        for root in found:
            if not _is_ours(root) or (launcher := _launcher_of(root)) is None or (state := record_state(launcher, machine=machine_tag())) == "alive":
                continue
            if state == "dead" and not other_servers.any_left(root / "data"):
                done.append((root, erase(root)))
            elif not other_servers.is_this_process(launcher) and not other_servers.any_running(root / "data"):  # this session's own; one that is ending
                done.append((root, [f"it cannot be told whether it still runs, so {root} was left as it is"]))
    return done


def _say(text: str) -> None:
    with contextlib.suppress(OSError, ValueError):  # a closed terminal must not cost the erase
        print(text, flush=True)


class _Child:
    """The server, and the signals that reach the launcher: each is passed on, and the launcher stays until the server has ended."""

    def __init__(self) -> None:
        self.process: subprocess.Popen | None = None
        self.stop = False

    def pass_on(self, *_signal_and_frame: object) -> None:
        self.stop = True
        if self.process is not None and os.name != "nt":  # there a "signal" is a hard kill, and a console's own Ctrl-C reaches the server by itself
            with contextlib.suppress(OSError):
                self.process.send_signal(signal.SIGTERM)

    def run(self, argv: list[str], env: dict[str, str]) -> None:
        with contextlib.suppress(ValueError, OSError):  # not the main thread
            signal.signal(signal.SIGTERM, self.pass_on)
            if hasattr(signal, "SIGHUP"):
                signal.signal(signal.SIGHUP, self.pass_on)
        if self.stop:
            return
        self.process = subprocess.Popen([sys.executable, "-m", "src.api.main", *argv], env=env)
        if self.stop:
            self.pass_on()  # one that came between the two lines above
        while True:
            try:
                self.process.wait()
                break
            except KeyboardInterrupt:
                self.pass_on()


def run(argv: list[str]) -> None:
    """The launcher's part, from the first line it prints to the last."""
    root, in_memory = _make()
    env = _environment(root)
    for name in _ELSEWHERE:
        os.environ.pop(name, None)
    os.environ.update({k: env[k] for k in ("OO_DATA_DIR", "OO_AUDIT_DIR", "OO_AUDIT_EARLIER_DIR")})  # what the erase loads here never makes or opens the person's own library
    try:
        for _root, short in sweep():
            _say("An earlier temporary session had not been erased. It is now." if not short else "An earlier temporary session could not be fully erased: " + "; ".join(short) + ".")
        _say(f"Temporary session. Its data is kept in this computer's memory ({root}) and erased when it ends. If this computer uses swap, parts of it can still be written to the disk."
             if in_memory else
             f"Temporary session. Its data is kept on this computer's disk ({root}) and erased when it ends.")
        _say("Ctrl-C to stop.")
        _Child().run(argv or ["serve"], env)
    except KeyboardInterrupt:
        pass
    finally:
        while True:  # a further Ctrl-C does not cut the erase
            try:
                short = erase(root)
                break
            except KeyboardInterrupt:
                continue
        _say("The temporary session was erased." if not short else "THE ERASE MAY BE INCOMPLETE: " + "; ".join(short) + ".")


# -- the server's part ------------------------------------------------------------------------------------------------


def _launcher_gone(root: Path) -> bool:
    from src.safety.process_owner import machine_tag, record_state

    return record_state(_launcher_of(root), machine=machine_tag()) == "dead"


def hold_the_session() -> None:
    """The server's first step, before a log or a library is made. Its record is in the session's folder from here on, so no later session takes that for a dead one's. When
    one already did (the launcher was killed before this server had come this far), it ends: it would make the folder again, unmarked, and nothing would ever erase it. Not
    covered: the milliseconds in which a later session is erasing the folder and has already looked for servers."""
    from src.safety import other_servers

    root = Path(os.environ.get(ENV_ROOT, ""))
    if not root.name.startswith(PREFIX) or Path(os.environ.get("OO_DATA_DIR", "")) != root / "data":
        return  # a variable that came from elsewhere
    other_servers.register()
    if not _is_ours(root) or _launcher_of(root) is None:
        sys.exit("The temporary session this server belongs to is over.")


def watch_the_launcher() -> bool:
    """Called as the server starts: when this is a temporary session's and its launcher goes, erase the session and close. Whether it watches."""
    given = os.environ.get(ENV_ROOT)
    if not given:
        return False
    root = Path(given)
    if not _is_ours(root) or _launcher_of(root) is None or Path(os.environ.get("OO_DATA_DIR", "")) != root / "data":
        return False  # a variable that came from elsewhere: nothing is ever erased because of it alone
    threading.Thread(target=_watch, args=(root,), name="oo-ephemeral-watch", daemon=True).start()
    return True


def _watch(root: Path) -> None:
    while not _launcher_gone(root):
        time.sleep(_LOOK_EVERY_S)
    if not root.is_dir():
        return
    from src.api import control_lane
    from src.ingest import end_what_the_switch_stops, engage_kill_switch
    from src.safety import panic_wipe
    from src.safety.children import end_every_child, start_no_more
    from src.safety.shutdown import request_shutdown

    _LOG.warning("the temporary session's launcher is gone: erasing the session and closing")
    engage_kill_switch()  # in the order of the wipe the page asks for (src/api/safety.py): nothing is fetched, and nothing started, while the session is erased
    start_no_more()
    control_lane.start(end_what_the_switch_stops)
    control_lane.start(end_every_child)
    try:
        control_lane.erase_first(lambda: (panic_wipe(confirm=True), erase(root)))
    finally:
        request_shutdown(confirm=True, delay=0.0)
