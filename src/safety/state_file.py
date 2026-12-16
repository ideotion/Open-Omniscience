"""Small JSON state files that hold the user's own choices: an unreadable one is never read as empty (row 1028, R1024).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Before: ``annotations/mine.json``, ``integrity_collapse.json``, ``briefing_dismissed.json`` and
``briefing_dismiss_reasons.json`` were each read with a ``try`` that answered "empty" when the file could not be read. The
next edit then wrote the one new entry over the file, and every earlier annotation, collapse or dismissal was gone, with
no copy kept and the page saying "No annotations yet". The app's own writes are atomic, so the damage has to come from
outside (a disk fault, a sync tool, a hand edit, a crash of an older build), but when it comes the user's work must not go
with it.

Now, :func:`read_json_state`:

* a file that is absent reads as ``None`` (nothing kept yet);
* a file whose bytes are damaged (not UTF-8, not JSON, nested too deeply, the wrong shape, or an ``EIO`` read) is MOVED
  ASIDE, under the file's lock, to ``<name>.unreadable-<UTC time>`` (``-2``, ``-3`` ... when that name is taken: an earlier
  copy is never overwritten), the folder is flushed, and the read answers ``None`` so the next save starts a fresh file
  beside the kept copy. :func:`set_aside_copies` lists every such copy, and the page names them on Home and in the
  annotations panel until the user moves or deletes them;
* any other read error (too many open files, a Windows sharing violation while another process holds the file, a
  permission problem) says nothing about the bytes, so nothing is moved and :class:`StateFileUnavailable` is raised: a
  reader shows the state as empty for that one request, and a read-change-write REFUSES, because saving would replace a
  file that may be whole;
* a damaged file that cannot be moved aside (a read-only folder, a file another process holds open on Windows) raises
  :class:`StateFileUnavailable` too, for the same reason.

What this does not do: it does not repair a damaged file, and it cannot tell a hand edit that is valid JSON of the right
shape from the app's own content. The copies sit beside the file, are not in a backup (the backup takes ``*.json``), and
are removed by an erase like the file they came from (``src/safety/data_scope.py`` strips the ending).
"""

from __future__ import annotations

import errno
import json
import logging
import os
import stat
from collections.abc import Callable
from contextlib import nullcontext, suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

_LOG = logging.getLogger(__name__)

#: The ending a set-aside copy carries: ``<name>.unreadable-<YYYYMMDDTHHMMSSZ>`` with ``-<n>`` when that name is taken.
SET_ASIDE_INFIX = ".unreadable-"


#: The refusal a read-change-write answers with while the file cannot be read (a locale key: the page translates the whole message).
BUSY_DETAIL = "This file could not be read just now, so nothing was changed. Try again in a moment."


class StateFileUnavailable(OSError):
    """The state file could not be read and nothing about its bytes is known, or it is damaged and could not be moved aside: a save must not replace it."""


def _identity(p: Path) -> tuple[int, int, int] | None:
    """The regular file at ``p`` as (inode, modification time in ns, size), or None when there is no regular file."""
    try:
        st = p.stat()
    except OSError:
        return None
    return (st.st_ino, st.st_mtime_ns, st.st_size) if stat.S_ISREG(st.st_mode) else None


def _aside_name(path: Path, stamp: str, n: int) -> Path:
    return path.with_name(f"{path.name}{SET_ASIDE_INFIX}{stamp}" + (f"-{n}" if n > 1 else ""))


def _move_aside(path: Path, ident: tuple[int, int, int] | None) -> Path | None:
    """Move ``path`` to a new ``.unreadable-`` name, never over an existing one. ``None`` when the file read as damaged is no longer there (another writer
    moved or replaced it in between: the caller reads again). Raises :class:`StateFileUnavailable` when it cannot be moved."""
    from src.safety.file_lock import flush_folder

    if ident is None or _identity(path) != ident:
        return None
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    for n in range(1, 1000):
        dest = _aside_name(path, stamp, n)
        try:
            # A second name for the same file fails, never overwrites, when the name is taken, even by another process at the same moment.
            os.link(path, dest)
        except FileExistsError:
            continue
        except FileNotFoundError:
            return None  # gone since the check (another writer moved or replaced it): the caller reads again
        except OSError:
            # A drive that cannot give a file a second name (FAT, exFAT, some network shares): a rename to a name checked free under the lock.
            if os.path.lexists(dest):
                continue
            if _identity(path) != ident:
                return None
            try:
                os.rename(path, dest)
            except FileNotFoundError:
                return None
            except OSError as fault:
                raise StateFileUnavailable(errno.EIO, f"{path.name} is damaged and could not be moved aside ({type(fault).__name__})") from fault
        else:
            if _identity(dest) != ident:  # the second name went to a file that replaced the damaged one between the check and the link
                with suppress(OSError):
                    os.unlink(dest)
                return None
            if _identity(path) != ident:  # replaced in between by a writer outside the lock: its new file keeps its name
                with suppress(OSError):
                    os.unlink(dest)
                return None
            try:
                os.unlink(path)
            except FileNotFoundError:
                pass  # gone already: the copy holds the damaged bytes
            except OSError as fault:
                with suppress(OSError):
                    os.unlink(dest)
                raise StateFileUnavailable(errno.EIO, f"{path.name} is damaged and could not be moved aside ({type(fault).__name__})") from fault
        with suppress(OSError):
            flush_folder(path.parent)
        return dest
    raise StateFileUnavailable(errno.EEXIST, f"{path.name} is damaged and no free name was found to keep it under")


def read_json_state(path: Path, *, shape: Callable[[Any], bool] | None = None, locked: bool = False, label: str = "") -> Any | None:
    """The parsed JSON of ``path``, or ``None`` when it is absent or was damaged and has just been moved aside. ``shape`` says whether the parsed value
    is the file's own shape (a wrong shape is damage). ``locked``: the caller already holds :func:`file_lock` on ``path`` (it is not re-entrant).
    Raises :class:`StateFileUnavailable` as the module says."""
    from src.safety.file_lock import file_lock

    path = Path(path)
    name = label or path.name
    for _attempt in range(3):
        ident = _identity(path)  # taken BEFORE the read: a file replaced after it has another identity, and is not moved
        try:
            raw = path.read_bytes()
        except FileNotFoundError:
            return None
        except IsADirectoryError as fault:
            raise StateFileUnavailable(errno.EISDIR, f"{name} is a folder, not a file") from fault
        except OSError as fault:
            if fault.errno != errno.EIO:
                raise StateFileUnavailable(fault.errno or errno.EIO, f"{name} could not be read just now ({type(fault).__name__})") from fault
            raw = None  # EIO: the bytes themselves cannot be read back
        if raw is not None:
            try:
                data = json.loads(raw.decode("utf-8"))
                if shape is None or shape(data):
                    return data
            except (UnicodeDecodeError, json.JSONDecodeError, RecursionError, ValueError):
                pass
        with nullcontext() if locked else file_lock(path):
            kept = _move_aside(path, ident)
        if kept is not None:
            # The class only: the file holds the user's own notes and choices, never written into a log.
            _LOG.warning("%s could not be read; it was kept as %s and a fresh file is started beside it", name, kept.name)
            return None
    raise StateFileUnavailable(errno.EAGAIN, f"{name} kept changing while it was read")


def _watched() -> list[tuple[str, Path]]:
    """The state files this rule covers, by kind, where the app keeps them."""
    from src.paths import data_dir

    base = data_dir()
    return [
        ("annotations", base / "annotations" / "mine.json"),
        ("collapse", base / "integrity_collapse.json"),
        ("dismissed", base / "briefing_dismissed.json"),
        ("dismiss_reasons", base / "briefing_dismiss_reasons.json"),
    ]


def set_aside_copies(kind: str | None = None) -> list[dict]:
    """Every kept copy of a damaged state file, oldest first: ``kind``, ``file`` (the state file's name), ``kept_as`` (the copy's path inside the data
    folder, with "/") and ``at`` (UTC, from the copy's name). Read by name only; nothing is opened. ``kind`` limits it to one kind."""
    from src.paths import data_dir

    base = data_dir()
    out: list[dict] = []
    for k, path in _watched():
        if kind is not None and k != kind:
            continue
        try:
            names = os.listdir(path.parent)
        except OSError:
            continue
        prefix = path.name + SET_ASIDE_INFIX
        for nm in sorted(names):
            if not nm.startswith(prefix):
                continue
            stamp = nm[len(prefix):].split("-", 1)[0]
            try:
                at = datetime.strptime(stamp, "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC).isoformat()
            except ValueError:
                at = None
            try:
                rel = (path.parent / nm).relative_to(base).as_posix()
            except ValueError:
                rel = nm
            out.append({"kind": k, "file": path.name, "kept_as": rel, "at": at})
    out.sort(key=lambda e: (e["at"] or "", e["kept_as"]))
    return out
