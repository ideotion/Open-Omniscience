"""R833 (row 426): an import refused before activation removes the safety copy it made itself, and only that one.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

WHY. Each import run takes a full copy of the live corpus before it changes anything (the pre-restore safety net, R827
R5/R6). Only a commit pruned old copies, so a run refused before its swap left its copy behind: lane S measured 5.4 GB per
refused run (row 422), and three refusals in a row could fill the disk the free-space check guards.

WHAT IS REMOVED, AND WHEN (R833):

1. Only a copy THIS process made in THIS run, known by what was recorded when it was made: its path, and the (device,
   inode, size, modification and change times) of the file the copy wrote, so a new file on a reused inode is not it. Never a name pattern: a ``pre-restore-*.db`` this process did not make is
   never touched here.
2. Only when the durable record says the run never reached its swap. The record (``import-safety-copies.json`` in the
   data folder) says ``made`` when the copy is made and ``activated`` just before the swap; a record that is missing,
   unreadable or says anything else is read as "after activation", and the copy is kept. The in-memory record is
   dropped first at the swap, so even a record that could not be rewritten never lets an activated copy go.
3. Only when the live corpus is still the file the copy was taken from, unchanged since the copy ended: the same (device, inode), size and
   modification time, the same first 100 bytes, and the same log state (the ``-wal`` file's size, time and 32-byte
   header). The bytes are read through :func:`src.database.connect.store_reader`, which never closes a descriptor
   SQLite still relies on (R789), and only an HMAC of them under a key held in memory is kept: no header or salt byte is
   ever written anywhere (R828). Anything that cannot be confirmed keeps the copy, and the report says why.
4. The removal is an ordinary delete of one regular file, never through a link, inside the data folder (R783/R799),
   worded "safety copy removed: the import was refused before any change", never "destroyed" or "wiped".
5. Nothing here runs at a start: a crash between the refusal and the removal leaves the copy, and it is listed with the
   others (:func:`leftovers`) rather than removed silently.

Copies made after an activation, by an earlier run or by another process stay; :func:`leftovers` counts them and their
total size for the import report and the backups screen.

ROW 428 (R835 (b)): ONE COPY REMOVED BY HAND, BY ONE CLICK. :func:`list_copies` lists every copy with what the app recorded when
it made it; :func:`remove_copy` deletes one, and only one the record names:

1. Identity is what was recorded when the copy was made: its name in the data folder and the (device, inode, size, modification
   and change times) of the file, written into the durable record beside its state (never a byte of the file). It is checked
   through a descriptor held on the file at delete time; a missing record, a missing entry or a mismatch refuses with "could not
   be identified" and touches nothing. A copy with no record is never offered, only counted.
2. Refused while an import, restore, backup, snapshot or erase is running (the caller names them, :func:`remove_copy`'s
   ``busy``), and for the copy of the most recent import that was refused or did not finish until a later import has completed
   and been checked (:func:`note_run_verified`, :data:`VERIFIED_KEY`).
3. An ordinary delete: one regular file, never through a link, inside the data folder (R783/R799), worded "deleted", never
   "erased", "destroyed" or "securely removed" (R797/R815). The freed size is the drive's free space measured before and
   after the delete, never assumed, and absent when it did not go up (R785). Its at-rest record entry goes with it (R828).
"""

from __future__ import annotations

import contextlib
import errno
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import shutil
import stat
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Any

from src.monitoring import sentence
from src.monitoring.secret_scrub import log_failure
from src.paths import data_dir

#: The durable record of each safety copy's state: ``{"<file name>": {"state": "made" | "activated", "at": iso}}``. Names and
#: states only; never a byte of the corpus.
RECORD_NAME = "import-safety-copies.json"
_LOG = logging.getLogger("backup.own_net")
MADE = "made"
ACTIVATED = "activated"
#: The record's two keys that are not a copy's name. ``SEQ_KEY``: the last serial given to a copy (each copy's entry carries
#: its own ``seq``). ``VERIFIED_KEY``: ``{"covers": <seq>}``, the highest serial when the last import run completed and was
#: checked. Serials, never the clock: a clock stepped back must never make a later copy look older than the mark.
SEQ_KEY = "~seq"
VERIFIED_KEY = "~last-verified-run"
#: R843: ``{"covers": <seq>}``, the highest serial when the last import run ended "done" WITHOUT a whole-file check of the
#: corpus it left (``note_run_unchecked``). It frees nothing; it only says why the copies it covers are still held.
UNCHECKED_KEY = "~last-done-unchecked"
#: Rows 1046/1048 (security reads): ``{"<file name>": {"file": [identity after the rewrite], "outcome": "whole" | "partial" | "pending",
#: "plain": true | null}}`` for a copy this app overwrote whose name could not then be removed, so a later delete rewrites it
#: again and never reads its rewritten first bytes as "encrypted".
OVERWRITTEN_KEY = "~overwritten"
#: Row 1497: ``["pre-encrypt-….db", ...]``: a copy an encryption made and then stopped after the database's log was removed, so
#: the copy may hold saves the database does not. Never offered for erasing.
COMPLETE_KEY = "~complete-copies"
_RESERVED = (SEQ_KEY, VERIFIED_KEY, UNCHECKED_KEY, OVERWRITTEN_KEY, COMPLETE_KEY)
#: The exact name of a safety copy: ``pre-restore-<UTC stamp>.db``. ASCII digits only; \Z: a name ending in a newline is
#: never one.
COPY_NAME = r"^pre-restore-[0-9]{8}T[0-9]{6}Z\.db\Z"

REMOVED = "safety copy removed: the import was refused before any change"

#: Why a copy was kept (the report says which).
KEPT_NOT_OURS = "kept: this run did not create it"
KEPT_ACTIVATED = "kept: the import may already have changed your corpus (its record says so, or could not be read)"
KEPT_UNCONFIRMED = "kept: the corpus could not be confirmed unchanged since the copy was made"
KEPT_CHANGED = "kept: your corpus changed after the copy was made"
KEPT_NOT_THE_FILE = "kept: the file at that name is not the copy this run made"
KEPT_NOT_REMOVED = "kept: the copy could not be removed"

_KEY = secrets.token_bytes(32)  # process-local: what the state holds is an HMAC under it, never the bytes (R828)
_LOCK = threading.Lock()


@dataclass(frozen=True)
class _Own:
    path: str
    file: tuple[int, ...]  # (st_dev, st_ino, st_size, st_mtime_ns, st_ctime_ns) of the copy as it was made: a reused inode differs
    live: dict | None  # the live corpus as the copy ended; None when it could not be read


_OWN: dict[str, _Own] = {}


def _file_id(st: os.stat_result) -> tuple[int, ...]:
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def _mac(b: bytes) -> str:
    return hmac.new(_KEY, b, hashlib.sha256).hexdigest()


def _head_of(path: Path, n: int, ident: tuple[int, int]) -> str | None:
    """HMAC of the first ``n`` bytes of the file at ``path``, only if the bytes read are of the file ``ident`` names. R789: through
    the lock-safe reader."""
    from src.database.connect import read_at, store_reader

    with store_reader(path) as fd:
        head = read_at(fd, n, 0)  # row 591: Windows has no os.pread
        after = os.fstat(fd)
    if (after.st_dev, after.st_ino) != ident:
        return None
    return _mac(head)


def live_state() -> dict | None:
    """The live corpus's identity and change state, or None when any part of it cannot be read (an unread state confirms
    nothing). Never raises."""
    from src.backup.sqlite_backup import live_db_path

    try:
        live = live_db_path()
        st = os.stat(live)
        if not stat.S_ISREG(st.st_mode):
            return None
        ident = (st.st_dev, st.st_ino)
        head = _head_of(live, 100, ident)
        if head is None:
            return None
        wal_path = live.with_name(live.name + "-wal")
        try:
            wst = os.stat(wal_path)
        except FileNotFoundError:
            wal: Any = None
        else:
            if not stat.S_ISREG(wst.st_mode):
                return None
            wal_head = _head_of(wal_path, 32, (wst.st_dev, wst.st_ino)) if wst.st_size else ""
            if wal_head is None:
                return None
            wal = [wst.st_size, wst.st_mtime_ns, wal_head]
        return {"ident": list(ident), "size": st.st_size, "mtime_ns": st.st_mtime_ns, "head": head, "wal": wal}
    except Exception:  # noqa: BLE001 - an unread state confirms nothing: the copy is kept
        return None


def _record_path() -> Path:
    return data_dir() / RECORD_NAME


def read_record() -> dict | None:
    """The durable record, or None when it is missing or unreadable (both read as "after activation")."""
    try:
        got = json.loads(_record_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return got if isinstance(got, dict) else None


def _record_for_write() -> dict:
    """The record to rewrite: ``{}`` only when there is none; a record that is there but cannot be read raises ``OSError``,
    so a write never replaces the other copies' entries with nothing (row 428 security read)."""
    path = _record_path()
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    try:
        got = json.loads(raw)
    except ValueError:
        raise OSError("the safety-copy record could not be read; it is left as it is") from None
    if not isinstance(got, dict):
        raise OSError("the safety-copy record could not be read; it is left as it is")
    return got


def _set_state(name: str, state: str | None, extra: dict | None = None, *, new_seq: bool = False) -> None:
    """Write ``state`` for ``name`` (None removes the entry), dropping the entries of copies no longer in the folder. The
    entry keeps what was recorded when the copy was made (row 428: its identity), plus ``extra``; ``new_seq`` gives it the
    next serial. Raises ``OSError`` when the record cannot be read or written."""
    from src.safety.file_lock import atomic_replace, file_lock
    from src.utils.interrupts import kept_items

    path = _record_path()
    with file_lock(path):
        cur = _record_for_write()
        folder = path.parent
        # kept_items: a filtered comprehension in a frame of its own, never under this file lock's cleanup (src/utils/interrupts.py)
        out = kept_items(
            cur, lambda k, v: k != name and (k in _RESERVED or (isinstance(v, dict) and (folder / k).exists()))
        )
        if state is not None:
            old = cur.get(name)
            entry = {**(old if isinstance(old, dict) else {}), **(extra or {}), "state": state,
                     "at": datetime.now(UTC).isoformat(timespec="seconds")}
            if new_seq:
                seq = cur.get(SEQ_KEY)
                seq = (seq if isinstance(seq, int) and not isinstance(seq, bool) and seq >= 0 else 0) + 1
                out[SEQ_KEY] = seq
                entry["seq"] = seq
            out[name] = entry
        atomic_replace(path, json.dumps(out, sort_keys=True))


def note_made(net: Path) -> None:
    """Record ``net`` as a safety copy this process made in this run, with the live corpus's state as the copy ended. A copy
    is taken under the write gate with the log drained, so its end is the moment the two match; a later change to the
    corpus, the swap above all, moves that state, and the copy is then kept. Never raises: a copy that could not be
    recorded is simply never removed here."""
    try:
        st = os.lstat(net)
        if not stat.S_ISREG(st.st_mode):
            return
        live = live_state()
        # Row 428: what identifies the copy later, for a removal by hand after a restart (never a byte of it).
        extra: dict = {"file": list(_file_id(st)), "made_ns": time.time_ns()}
        if live is not None:
            # Row 1046 (R1035, R1039): the live corpus's device and file number as the copy ended. While the copy is still only
            # "made" and the corpus is still that very file, its restore never replaced the corpus (a swap puts another file at
            # the corpus's name), so the copy is offered for deletion by hand.
            extra["live"] = list(live["ident"])
        _set_state(net.name, MADE, extra, new_seq=True)
        with _LOCK:
            _OWN[str(net)] = _Own(str(net), _file_id(st), live)
    except Exception:  # noqa: BLE001 - unrecorded = kept, the safe side
        with _LOCK:
            _OWN.pop(str(net), None)


def forget(net: Path) -> None:
    """The copy is gone another way (a read-back that failed removed it): drop both records. Never raises."""
    with _LOCK:
        _OWN.pop(str(net), None)
    with suppress(Exception):
        _set_state(Path(net).name, None)


def note_activation(net: Path | None) -> bool:
    """Just before a swap: the copy is now the state to return to. The in-memory record goes first (it cannot fail), so
    nothing in this process removes the copy even if the durable record below cannot be written; the durable record then
    says ``activated``. Never raises. Returns False only when a readable record still says the copy is ``made`` after the
    write failed: the caller then refuses the swap, because that copy would be offered for deletion as unused (rows 1046/1048).
    A record that cannot be read offers no copy (every one is held), and one already ``activated`` is what the swap needs."""
    if net is None:
        return True
    with _LOCK:
        _OWN.pop(str(net), None)
    try:
        _set_state(Path(net).name, ACTIVATED)
    except Exception:  # noqa: BLE001 - said to the caller through the re-read below
        try:
            rec = read_record()
        except Exception:  # noqa: BLE001 - unreadable: nothing is offered from it
            return True
        if rec is None:
            return True
        entry = rec.get(Path(net).name)
        return not (isinstance(entry, dict) and entry.get("state") == MADE)
    return True


def is_own(net: Path) -> bool:
    with _LOCK:
        return str(net) in _OWN


def remove_if_refused_before_activation(net: Path) -> dict:
    """The R833 removal: ``{"removed": True, "name", "bytes", "message": REMOVED}`` or ``{"removed": False, "name", "bytes",
    "message": <why it was kept>}``. Never raises; anything unconfirmed keeps the copy."""
    net = Path(net)
    with _LOCK:
        own = _OWN.get(str(net))
    out: dict = {"removed": False, "name": net.name, "bytes": None}
    if own is None:
        return {**out, "message": KEPT_NOT_OURS}
    out["bytes"] = own.file[2]
    entry = (read_record() or {}).get(net.name)
    if not isinstance(entry, dict) or entry.get("state") != MADE:
        return {**out, "message": KEPT_ACTIVATED}
    if own.live is None:
        return {**out, "message": KEPT_UNCONFIRMED}
    now = live_state()
    if now is None:
        return {**out, "message": KEPT_UNCONFIRMED}
    if now != own.live:
        return {**out, "message": KEPT_CHANGED}
    try:
        folder = data_dir()
        if net.parent != folder:
            return {**out, "message": KEPT_NOT_THE_FILE}
        held = _open_folder()
        try:
            st = held.lstat(net.name)
            if not stat.S_ISREG(st.st_mode) or _file_id(st) != own.file:
                return {**out, "message": KEPT_NOT_THE_FILE}
            # By name through the folder handle (by path on Windows: row 591), right after the identity check: there is no
            # unlink-by-inode, and nothing in the app renames a file onto a pre-restore name, so the gap between the stat and
            # the unlink is accepted.
            held.unlink(net.name)
        finally:
            held.close()
    except FileNotFoundError:
        return {**out, "message": KEPT_NOT_THE_FILE}
    except OSError:
        return {**out, "message": KEPT_NOT_REMOVED}
    with _LOCK:
        _OWN.pop(str(net), None)
    with suppress(Exception):
        _set_state(net.name, None)
    with suppress(Exception):
        from src.database import at_rest_state

        at_rest_state.forget_copy(net)  # R823 / R828 (4): its at-rest record entry goes with the file
    return {**out, "removed": True, "message": REMOVED}


def leftovers() -> dict:
    """The safety copies in the data folder, by count and total size (R833 point 3): ``{"count", "bytes", "names"}``. File
    names only: the folder's path is added by the import status at read time, for the screen, and never stored (R835). Regular
    files of the exact ``pre-restore-<UTC stamp>.db`` shape only; never follows a link. Never raises."""
    import re

    shape = re.compile(COPY_NAME)
    count, total, names = 0, 0, []
    try:
        for entry in os.scandir(data_dir()):
            if not shape.match(entry.name):
                continue
            try:
                st = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            if stat.S_ISREG(st.st_mode):
                count += 1
                total += st.st_size
                names.append(entry.name)
    except OSError:
        return {"count": None, "bytes": None, "names": []}
    return {"count": count, "bytes": total, "names": sorted(names)}


# --------------------------------------------------------------------------------------------------------------------------
# Row 428 (R835 (b)): one safety copy removed by hand.
# --------------------------------------------------------------------------------------------------------------------------

DELETED = "Safety copy deleted."
DELETED_FREED = "Safety copy deleted. Free space on that drive went up by {size}."
NOT_IDENTIFIED = "This safety copy could not be identified, so nothing was deleted. You can delete it by hand from your data folder."
LATEST_UNFINISHED = (
    "This safety copy was made after the last import that completed and was checked. It can be deleted once a later "
    "import has completed and been checked."
)
NOT_CHECKED_WHOLE = (
    "The corpus has not been checked whole since this safety copy was made. It can be deleted once a later import has "
    "completed and the whole corpus has been checked."
)
NOT_DELETED = "The safety copy could not be deleted."
#: Rows 1046/1048 (R1035, R1036, R1039): the outcome of a delete that overwrote the copy first, in the erase's words (R797).
OVERWRITTEN = "Safety copy overwritten, then deleted."
PARTIAL = (
    "Safety copy partially overwritten, then deleted: the overwrite stopped before the end (to keep free space on the drive, or "
    "a write failed), so parts of it may remain recoverable on the disk."
)
LIMIT_PLAIN = (
    "It was not encrypted. On an SSD or a copy-on-write file system (APFS, btrfs, ZFS), the drive may still keep old copies of "
    "its blocks."
)
LIMIT_UNREAD = (
    "Whether it was encrypted could not be read, so it was overwritten first. On an SSD or a copy-on-write file system (APFS, "
    "btrfs, ZFS), the drive may still keep old copies of its blocks."
)
OVERWRITTEN_NOT_DELETED = "The safety copy was overwritten, but the file could not be deleted afterwards."
PARTIAL_NOT_DELETED = (
    "The safety copy was partially overwritten, so parts of it may remain recoverable, and the file could not be deleted "
    "afterwards. Deleting it again overwrites it again."
)
KEPT_AFTER_OVERWRITE = {"whole": OVERWRITTEN_NOT_DELETED, "partial": PARTIAL_NOT_DELETED}
NOT_OVERWRITTEN = (
    "The safety copy was not deleted: it may not be encrypted, and it could not be overwritten first. Nothing was changed."
)
#: Row 1046 (R1035): beside the Delete button of a copy whose restore stopped before it replaced the corpus.
UNUSED = "The restore this copy was made for stopped before it replaced your corpus, so your corpus does not depend on it."
BUSY = "A safety copy cannot be deleted while an import, restore, backup, snapshot or erase is running."

_DELETE_LOCK = threading.Lock()


def current_seq() -> int | None:
    """The last serial given to a copy (0 when none yet), or None when the record cannot be read."""
    rec = read_record()
    if rec is None:
        return 0 if not _record_path().exists() else None
    seq = rec.get(SEQ_KEY, 0)
    return seq if isinstance(seq, int) and not isinstance(seq, bool) else None


def _mark(key: str, covers: int | None) -> None:
    """Set ``key`` to ``{"covers": n}``: ``covers`` (the serial the caller read when its evidence held), never above the
    record's own serial, and never below the mark already there (a mark only moves forward)."""
    from src.safety.file_lock import atomic_replace, file_lock

    path = _record_path()
    with file_lock(path):
        cur = _record_for_write()
        seq = cur.get(SEQ_KEY)
        top = seq if isinstance(seq, int) and not isinstance(seq, bool) else 0
        want = top if covers is None else min(int(covers), top)
        old = cur.get(key)
        had = old.get("covers") if isinstance(old, dict) else None
        if isinstance(had, int) and not isinstance(had, bool) and had > want:
            want = had
        cur[key] = {"covers": want}
        if key == VERIFIED_KEY:  # row 1497: when the newest copy this mark covers was made, kept after that copy is gone
            cur[key]["made_ns"] = max([_covered_until({**cur, key: old}), *(g[1] for g in map(_recorded, cur.values()) if g and g[2] <= want)])
        atomic_replace(path, json.dumps(cur, sort_keys=True))


def note_run_verified(covers: int | None) -> None:
    """An import run completed and its corpus was checked whole: every copy up to serial ``covers`` -- the serial read
    when that check passed (R843), so a copy made after the check is never covered -- is no longer the copy of the most
    recent unfinished run. ``covers`` is required and None moves nothing: no serial read at the check is no evidence for
    any copy. Never raises: an unwritten mark only keeps the newest copies protected."""
    if covers is None:
        return
    with suppress(Exception):
        _mark(VERIFIED_KEY, covers)


def note_restore_checked(report: Any, *, stopped: bool = False) -> None:
    """Row 1497 (ruling 12-24 17:23Z): a restore made OUTSIDE the import queue that completed, its whole-library check finding no
    problem, is a later point at which the library is known good, as a queue run that ends well is. An item of a running queue is
    not noted here: the queue decides for its whole run. Never raises: nothing noted only keeps the copies."""
    try:
        ver = report.get("verification") if isinstance(report, dict) else None
        if stopped or not isinstance(ver, dict) or report.get("committed") is not True:
            return
        if ver.get("file_check") != "full" or ver.get("file_ok") is not True:
            return
        from src.backup.import_queue import get_import_queue
        from src.backup.merge import unverified_activation

        if get_import_queue().status().get("state") == "running" or unverified_activation() is not None:
            return
        # up to the copy THIS restore made or reused, never one made since: the check saw the library as the restore left it
        entry = _recorded((read_record() or {}).get(Path(str(report.get("pre_restore_snapshot") or "")).name))
        if entry is not None:
            note_run_verified(entry[2])
    except Exception as exc:  # noqa: BLE001 - the copies stay held
        log_failure(_LOG, "could not note the safety-copy mark after the restore", exc, level=logging.WARNING)


def note_complete_copy(name: str, complete: bool = True) -> bool:
    """Row 1497: ``name`` may be the only complete copy of its database (:data:`COMPLETE_KEY`), or, with ``complete`` False, no longer
    is. Returns whether the note is on the disk. Never raises."""
    from src.safety.file_lock import atomic_replace, file_lock

    path = _record_path()
    try:
        with file_lock(path):
            cur = _record_for_write()
            if (name in _names_in(cur)) is complete:
                return True
            cur[COMPLETE_KEY] = sorted({*_names_in(cur), name} - (set() if complete else {name}))
            atomic_replace(path, json.dumps(cur, sort_keys=True))
    except Exception as exc:  # noqa: BLE001 - the encryption's own refusal must reach the person
        log_failure(_LOG, "could not note that an encryption's copy is the complete one", exc)
        return False
    return True


def _names_in(record: dict) -> list[str]:
    got = record.get(COMPLETE_KEY)
    return [n for n in got if isinstance(n, str)] if isinstance(got, list) else []


def may_be_the_complete_copy(name: str) -> bool:
    """Whether ``name`` was noted by :func:`note_complete_copy`; True too when the record is there and cannot be read."""
    try:
        return name in _names_in(_record_for_write())
    except OSError:
        return True


def note_run_unchecked(covers: int | None = None) -> None:
    """R843: an import run ended "done" but the corpus it left was not checked whole in that state, so the mark does NOT
    move; the copies up to serial ``covers`` (read when the run's end decided) are noted as held for that reason
    (:data:`NOT_CHECKED_WHOLE`). Never raises."""
    with suppress(Exception):
        _mark(UNCHECKED_KEY, covers)


def _hold_reason(record: dict, name: str) -> str:
    """Why a held-back copy is held: the corpus was not checked whole since a run that ended "done" (R843), or the copy
    is newer than the last run that completed and was checked."""
    got = _recorded(record.get(name))
    mark = record.get(UNCHECKED_KEY)
    covers = mark.get("covers") if isinstance(mark, dict) else None
    if got is not None and isinstance(covers, int) and not isinstance(covers, bool) and covers >= got[2]:
        return NOT_CHECKED_WHOLE
    return LATEST_UNFINISHED


def _int(x: Any) -> bool:
    return isinstance(x, int) and not isinstance(x, bool)


def _recorded(entry: Any) -> tuple[tuple[int, ...], int, int] | None:
    """``(file identity, made_ns, seq)`` of a record entry made with all three, else None."""
    if not isinstance(entry, dict):
        return None
    f, made, seq = entry.get("file"), entry.get("made_ns"), entry.get("seq")
    if not (isinstance(f, list) and len(f) == 5 and all(_int(x) for x in f)):
        return None
    if not (isinstance(made, int) and not isinstance(made, bool) and isinstance(seq, int) and not isinstance(seq, bool)):
        return None
    return tuple(f), made, seq


def _held_back(record: dict, name: str) -> bool:
    """Whether ``name`` may not be deleted yet: every copy made after the last import run that completed and was checked
    (a serial above the mark's), so the copy of the most recent refused or unfinished run is always among them, whatever
    else made a copy since (a restore outside the import queue never sets the mark). A record without a serial for it
    holds it back too."""
    got = _recorded(record.get(name))
    if got is None:
        return True
    mark = record.get(VERIFIED_KEY)
    covers = mark.get("covers") if isinstance(mark, dict) else None
    return not (isinstance(covers, int) and not isinstance(covers, bool) and covers >= got[2])


def _covered_until(record: dict) -> int:
    """Row 1497: when the newest copy covered by the last import that completed and was checked was made, in nanoseconds; 0 when no
    such import is recorded."""
    mark = record.get(VERIFIED_KEY)
    if not isinstance(mark, dict) or not _int(mark.get("covers")):
        return 0
    known = [g[1] for g in map(_recorded, record.values()) if g and g[2] <= mark["covers"]]
    return max([mark["made_ns"] if _int(mark.get("made_ns")) else 0, *known])


def may_be_swept(name: str) -> bool:
    """Row 1497 (coordinator, 2026-12-24): whether the app may remove the copy ``name`` BY ITSELF: never one made since the last
    import that completed and whose check found no problem, whatever its age. A copy the record does not name (an older version made
    it) is placed by the time in its name, and kept when that cannot be told. An unreadable record keeps every copy."""
    record = read_record()
    if record is None or not re.match(COPY_NAME, name):
        return False
    if _recorded(record.get(name)) is not None:
        return not _held_back(record, name)
    try:
        made = datetime.strptime(name[12:28], "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)
    except ValueError:
        return False
    return int(made.timestamp()) * 10**9 <= _covered_until(record)


def _proven_encrypted(path: Path) -> bool:
    """Whether this installation's record names this very file as a copy of a database read back with the key (R823). Never raises."""
    from src.database import at_rest_state

    doc = at_rest_state.read_record()
    return at_rest_state.entry_names(doc["stores"].get(at_rest_state.copy_key(path)), at_rest_state._mark(path), doc)


def sweep_copy(name: str, *, overwrite: bool = True) -> str:
    """The app's OWN removal of the copy ``name`` that :func:`may_be_swept` allows (row 1497). One not proven encrypted is
    overwritten first: ``"removed"``, ``"partial"`` (removed, the overwrite stopped early), ``"later"`` (it needs the overwrite and
    ``overwrite`` is False: a start does not wait for one) or ``"kept"`` (it could not be overwritten or removed: said in the log
    and tried again at the next pass). Never raises."""
    try:
        with _DELETE_LOCK:
            if not may_be_swept(name):
                return "kept"
            path = data_dir() / name
            proven = _proven_encrypted(path)
            if not proven and not overwrite:
                return "later"
            folder = _open_folder()
            try:
                with folder.reader(name) as fd:
                    held = os.fstat(fd)
                    plain = header_kind(fd)
                if not stat.S_ISREG(held.st_mode):
                    return "kept"
                done = "whole"
                if not proven:
                    prior = overwritten_before(name, held)
                    plain = prior.get("plain") if prior else plain
                    if not note_overwritten(name, held, "pending", plain):
                        return "kept"
                    done = overwrite_before_delete(folder, name, held)
                    if done not in ("whole", "partial"):
                        _undo_pending(name, held, prior, plain)
                        _LOG.warning("a safety copy past its time could not be overwritten, so it is kept: %s", name)
                        return "kept"
                    note_overwritten(name, held, done, plain)
                last = folder.lstat(name)
                if (last.st_dev, last.st_ino) != (held.st_dev, held.st_ino):
                    return "kept"
                folder.unlink(name)
                drop_overwritten(name)
            finally:
                folder.close()
            _set_state(name, None)
        from src.database import at_rest_state

        at_rest_state.forget_copy(path)  # R823 / R828 (4): its record entry goes with it
        return "removed" if done == "whole" else "partial"
    except Exception as exc:  # noqa: BLE001 - a background removal never breaks what called it
        log_failure(_LOG, "a safety copy past its time could not be removed", exc)
        return "kept"


def _live_ident() -> tuple[int, int] | None:
    """The live corpus's ``(st_dev, st_ino)`` by its own name, never through a link; None when it cannot be read."""
    from src.backup.sqlite_backup import live_db_path

    try:
        st = os.stat(live_db_path(), follow_symlinks=False)
    except Exception:  # noqa: BLE001 - unread: nothing is confirmed
        return None
    return (st.st_dev, st.st_ino) if stat.S_ISREG(st.st_mode) else None


def _unused(record: dict, name: str) -> bool:
    """Row 1046 (R1035, R1039): ``name`` is a copy whose restore never replaced the corpus, so nothing depends on it. All of: its
    durable entry still says ``made`` (never ``activated``); it recorded the live corpus's device and file number as it ended, and
    the live corpus is that very file now (a swap puts another file at its name); no run of this process still holds it; and the
    record of an unchecked activation, when there is one, does not name it. Anything unread or unrecorded holds it (False): a copy
    made by an earlier version, which recorded no corpus identity, stays held as before."""
    entry = record.get(name)
    if not isinstance(entry, dict) or entry.get("state") != MADE or _recorded(entry) is None:
        return False
    live = entry.get("live")
    if not (isinstance(live, list) and len(live) == 2 and all(_int(x) for x in live)):
        return False
    if is_own(data_dir() / name):
        return False
    now = _live_ident()
    if now is None or tuple(live) != now:
        return False
    try:
        from src.backup.merge import unverified_activation

        owed = unverified_activation()
    except Exception:  # noqa: BLE001 - unread: held
        return False
    if owed is not None:
        net = owed.get("safety_net") if isinstance(owed, dict) else None
        if not isinstance(owed, dict) or owed.get("unreadable") or (isinstance(net, str) and Path(net).name == name):
            return False
    return True


def _held(record: dict, name: str) -> bool:
    """Whether ``name`` may not be deleted by hand now: held back by the checked-run mark (:func:`_held_back`) and not a copy whose
    restore never replaced the corpus (:func:`_unused`)."""
    return _held_back(record, name) and not _unused(record, name)


def _plaintext(folder: Folder, name: str, ident: tuple[int, int]) -> bool | None:
    """True when the file's first 16 bytes are SQLite's own header (a plaintext copy), False when they are not, None when they
    could not be read from that very file. Never says "encrypted": a header that is not SQLite's is not evidence (R821)."""
    from src.database.connect import read_at

    try:
        with folder.reader(name) as fd:
            st = os.fstat(fd)
            if (st.st_dev, st.st_ino) != ident or not stat.S_ISREG(st.st_mode):
                return None
            head = read_at(fd, 16, 0)  # row 591: Windows has no os.pread
    except OSError:
        return None
    if len(head) < 16:
        return None
    return head == b"SQLite format 3\x00"


class Folder:
    """Row 591: the data folder the copies live in, reached through a held handle where the platform has ``dir_fd`` (POSIX), and
    by path where it has not (Windows, where ``os.supports_dir_fd`` is empty and a folder cannot be opened as a descriptor).
    The by-path form makes the same identity checks; what it cannot have is the handle's pin on the folder itself, so a folder
    swapped between two calls is not seen there. Raises OSError on open like the ``os.open`` it replaces."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = data_dir() if path is None else Path(path)
        self.dfd: int | None = None
        if os.open in os.supports_dir_fd and os.stat in os.supports_dir_fd and os.unlink in os.supports_dir_fd:
            self.dfd = os.open(self.path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0))
        elif not os.path.isdir(self.path) or os.path.islink(self.path) or os.path.isjunction(self.path):
            raise NotADirectoryError(sentence.said("{self_path_name} is not a folder", self_path_name=self.path.name))

    def close(self) -> None:
        if self.dfd is not None:
            os.close(self.dfd)
            self.dfd = None

    def enter(self, name: str, want: tuple[int, int]) -> Folder:
        """The folder ``name`` inside this one, held the same way and proven to be the one ``want`` names (its device and inode):
        never a link or a junction, and never another folder that took the name. Raises OSError otherwise."""
        inner = Folder.__new__(Folder)
        inner.path, inner.dfd = self.path / name, None
        if self.dfd is not None:
            inner.dfd = os.open(name, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0), dir_fd=self.dfd)
        try:
            st = os.fstat(inner.dfd) if inner.dfd is not None else os.lstat(inner.path)
            if (st.st_dev, st.st_ino) != want or not stat.S_ISDIR(st.st_mode) or (inner.dfd is None and os.path.isjunction(inner.path)):
                raise NotADirectoryError(errno.ENOTDIR, "not the folder that was looked at", name)
        except BaseException:
            inner.close()
            raise
        return inner

    def rmdir(self, name: str) -> None:
        if self.dfd is not None:
            os.rmdir(name, dir_fd=self.dfd)
        else:
            os.rmdir(self.path / name)

    def read_small(self, name: str, limit: int) -> bytes | None:
        """The content of a small ordinary file, or None: never through a link, never waiting on a pipe, never more than ``limit``."""
        try:
            fd = self.open_ro(name)
        except OSError:
            return None
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_size > limit:
                return None
            got = b""
            while True:  # the guard-clause form (src/utils/interrupts.py): an interrupt at the loop's jump still closes the file
                part = os.read(fd, limit + 1 - len(got)) if len(got) <= limit else b""
                if not part:
                    break
                got += part
            return got if len(got) <= limit else None
        except OSError:
            return None
        finally:
            os.close(fd)

    def listdir(self) -> list[str]:
        return os.listdir(self.dfd) if self.dfd is not None else os.listdir(self.path)

    def lstat(self, name: str) -> os.stat_result:
        if self.dfd is not None:
            return os.stat(name, dir_fd=self.dfd, follow_symlinks=False)
        return os.stat(self.path / name, follow_symlinks=False)

    @contextlib.contextmanager
    def reader(self, name: str) -> Iterator[int]:
        """A read-only descriptor for LOOKING at the ordinary file ``name``, never through a link: read it with
        :func:`~src.database.connect.read_at` only. A copy's name can be a second name of the library in use (a repair or an
        encryption gives the file one just before its swap), and on Linux and macOS closing any descriptor on a file drops this
        process's locks on it (row 1721), so there it is read through the store's shared descriptor (R789), checked to be on the
        very file the name led to in the held folder. Raises OSError like :meth:`open_ro`."""
        if os.name == "nt":
            own = self.open_ro(name)
            try:
                yield own
            finally:
                os.close(own)
            return
        from src.database.connect import store_reader

        at = self.lstat(name)
        if not stat.S_ISREG(at.st_mode):
            raise OSError(errno.EINVAL, "not an ordinary file", name)
        with store_reader(self.path / name) as fd:
            got = os.fstat(fd)
            if (got.st_dev, got.st_ino) != (at.st_dev, at.st_ino):
                raise OSError(errno.ESTALE, "not the file that was looked at", name)
            yield fd

    def refuse_a_second_name(self, name: str) -> None:
        """Raises OSError when ``name`` is not the file's only name: it may be the library in use under a second one, and opening and
        closing it would drop this process's locks (row 1721). Its callers erase, and refuse such a file anyway."""
        if self.lstat(name).st_nlink != 1:
            raise OSError(errno.EMLINK, "the file has another name", name)

    def open_to_erase(self, name: str) -> int:
        """:meth:`open_ro` for a file about to be erased: one with a second name is refused before it is opened."""
        self.refuse_a_second_name(name)
        return self.open_ro(name)

    def open_ro(self, name: str) -> int:
        """A read-only descriptor on the file ``name``, never through a link. By path, a name that is a link (or another reparse
        point) is refused before the open, and the caller compares the descriptor's identity with the record's anyway."""
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
        if self.dfd is not None:
            return os.open(name, flags, dir_fd=self.dfd)
        from src.backup.links import is_link_stat

        if is_link_stat(self.lstat(name)):
            raise OSError(errno.ELOOP, "a link is never followed", name)
        return os.open(self.path / name, flags)

    def open_rw(self, name: str) -> int:
        """A read-write descriptor on the file ``name``, never through a link (rows 1046/1048: the rewrite before a delete);
        the caller compares its identity with the file it judged. One with a second name is refused before it is opened."""
        self.refuse_a_second_name(name)
        flags = os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
        if self.dfd is not None:
            return os.open(name, flags, dir_fd=self.dfd)
        from src.backup.links import is_link_stat

        if is_link_stat(self.lstat(name)):
            raise OSError(errno.ELOOP, "a link is never followed", name)
        return os.open(self.path / name, flags)

    def unlink(self, name: str) -> None:
        if self.dfd is not None:
            os.unlink(name, dir_fd=self.dfd)
        else:
            os.unlink(self.path / name)

    def free_bytes(self) -> int | None:
        """The free space the user can write on the folder's drive; None when not readable."""
        try:
            if self.dfd is not None:
                v = os.statvfs(self.dfd)
                return int(v.f_bavail) * int(v.f_frsize)
            return int(shutil.disk_usage(self.path).free)
        except (OSError, AttributeError, TypeError, ValueError):
            return None


def _open_folder() -> Folder:
    return Folder()


def _free_bytes(folder: Folder) -> int | None:
    """The free space the user can write on the data folder's drive; None when not readable."""
    return folder.free_bytes()


def list_copies() -> dict:
    """Every safety copy in the data folder, for the list with its Delete buttons: ``{"copies": [{"name", "bytes", "made_at",
    "deletable", "reason", "plaintext"}], "unrecorded": n, "count": n, "bytes": n}``. Only a copy the record identifies is
    listed; any other is counted in ``unrecorded`` and never offered (R835 (b)). ``reason`` says why one cannot be deleted now
    (the most recent unfinished import's copy). ``kept``: how many stay until a later import or restore has been checked, recorded or
    not, and the room they take (row 1497). ``plaintext``: True, False, or None when not read. Never raises."""
    import re

    shape = re.compile(COPY_NAME)
    record = read_record() or {}
    out: dict = {"copies": [], "unrecorded": 0, "count": 0, "bytes": 0, "kept": {"n": 0, "bytes": 0}}
    try:
        folder = _open_folder()
    except OSError:
        return {"copies": [], "unrecorded": None, "count": None, "bytes": None, "kept": None}
    try:
        for name in sorted(folder.listdir()):
            if not shape.match(name):
                continue
            try:
                st = folder.lstat(name)
            except OSError:
                continue
            if not stat.S_ISREG(st.st_mode):
                continue
            out["count"] += 1
            out["bytes"] += st.st_size
            got = _recorded(record.get(name))
            if got is None or not _matches_record(name, st, got[0], partial(_plaintext, folder, name, (st.st_dev, st.st_ino))):
                out["unrecorded"] += 1
                if not may_be_swept(name):
                    out["kept"] = {"n": out["kept"]["n"] + 1, "bytes": out["kept"]["bytes"] + st.st_size}
                continue
            held = _held(record, name)
            if held:
                out["kept"] = {"n": out["kept"]["n"] + 1, "bytes": out["kept"]["bytes"] + st.st_size}
            out["copies"].append({
                "name": name,
                "bytes": st.st_size,
                "made_at": datetime.fromtimestamp(got[1] / 1e9, UTC).isoformat(timespec="seconds"),
                "deletable": not held,
                "reason": _hold_reason(record, name) if held else None,
                # Row 1046: said beside the Delete button of a copy left by a restore that stopped before its swap
                "note": UNUSED if not held and _held_back(record, name) else None,
                # a copy this app rewrote keeps what it was first said to be (its first bytes are now random)
                "plaintext": (mark.get("plain") if (mark := overwritten_before(name, st)) else _plaintext(folder, name, (st.st_dev, st.st_ino))),
            })
    except OSError:
        return {"copies": [], "unrecorded": None, "count": None, "bytes": None, "kept": None}
    finally:
        folder.close()
    return out


def remove_copy(name: str, busy: list[str] | Callable[[], list[str]] | None = None) -> dict:
    """Delete the ONE safety copy ``name`` (R835 (b)). ``busy`` names what is running (an import, restore, backup, snapshot
    or erase), or is a function that does, asked again just before the file is opened; anything named refuses.
    ``{"removed": True, "name", "freed": n | None, "message": DELETED or DELETED_FREED}`` or ``{"removed": False, "name",
    "message": <why>, "reason": <the OS's reason, for a failed delete>}``. ``freed`` is how much the drive's free space went
    up across the delete, measured (R785), and None when it did not go up or could not be read: a copy sharing blocks with
    the corpus (a cloned file), another name for it, or another program holding it open frees less than its size, and other
    writes on the drive meanwhile move the figure too. Never raises."""
    import re

    out: dict = {"removed": False, "name": None}
    if not isinstance(name, str) or not re.match(COPY_NAME, name):
        return {**out, "message": NOT_IDENTIFIED}  # a refused name is never echoed back
    out["name"] = name

    def _running() -> list[str]:
        if callable(busy):
            try:
                return list(busy())
            except Exception:  # noqa: BLE001 - unreadable = running
                return ["unknown"]
        return list(busy or [])

    if _running():
        return {**out, "message": BUSY, "busy": _running()}
    with _DELETE_LOCK:
        record = read_record()
        got = _recorded((record or {}).get(name))
        if record is None or got is None:
            return {**out, "message": NOT_IDENTIFIED}
        # From here the file is named by the record's own key (equal to the request's name, which already matched
        # COPY_NAME): the path the delete opens never comes from the request itself.
        name = next(k for k in record if k == name)
        if _held(record, name):
            return {**out, "message": _hold_reason(record, name)}
        now_busy = _running()
        if now_busy:
            return {**out, "message": BUSY, "busy": now_busy}
        try:
            folder = _open_folder()
        except OSError as exc:
            return {**out, "message": NOT_DELETED, "reason": exc.strerror or type(exc).__name__}
        try:
            try:
                # The kept handle: the very file the name leads to, never through a link, checked against the record.
                fd = folder.open_to_erase(name)
            except OSError:
                return {**out, "message": NOT_IDENTIFIED}
            fd_open = True
            try:
                held = os.fstat(fd)
                # The name must still lead to the held file just before the delete; the gap between this and the unlink is
                # the one R833's removal accepts (there is no unlink by inode, and nothing in the app renames onto this name).
                at = folder.lstat(name)
                # The record's whole identity is compared with a stat by NAME, as it was taken (note_made) and as the list
                # compares it: on Windows a stat by name and a stat of an open handle can disagree on the times (row 591,
                # seen on windows-2025 runners), so the handle is matched to the name by device and file number only.
                if not stat.S_ISREG(at.st_mode) or not stat.S_ISREG(held.st_mode) or not _matches_record(name, at, got[0], lambda: header_kind(fd)):
                    return {**out, "message": NOT_IDENTIFIED}
                if (at.st_dev, at.st_ino) != (held.st_dev, held.st_ino):
                    return {**out, "message": NOT_IDENTIFIED}
                # A second name given to the copy since it was made (someone keeping it) leaves it alone. POSIX also sees it in the
                # change time; Windows' change time is the creation time, so the handle's link count says it there (row 591).
                if held.st_nlink != 1:
                    return {**out, "message": NOT_IDENTIFIED}
                before = _free_bytes(folder)
                # Rows 1046/1048 (R1039): a copy that is plaintext, or whose first bytes could not be read, is overwritten through
                # the erase's own per-file rewrite before its name goes (R797's words for the outcome); an encrypted one is removed.
                # A file this app already rewrote (a delete whose unlink failed) is rewritten again and keeps what it was first
                # said to be: its rewritten first bytes are never read as "encrypted" (security reads A and B).
                prior = overwritten_before(name, at)  # by name, as the mark was written: a handle's times can differ on Windows (row 591)
                kind = prior.get("plain") if prior else header_kind(fd)
                overwrite = None
                if prior or kind is not False:
                    # marked before the rewrite starts: it writes the first page first and can run for minutes, and a stop inside
                    # it (quit, crash, power) must not leave random first bytes with no mark (delta read A on 2c99ace0a)
                    if not note_overwritten(name, held, "pending", kind):
                        return {**out, "message": NOT_OVERWRITTEN}
                    overwrite = overwrite_before_delete(folder, name, held)
                    if overwrite not in ("whole", "partial"):
                        _undo_pending(name, held, prior, kind)
                        return {**out, "message": overwrite}
                    # the rewrite moved the file's times: the record follows it, so a delete that then fails can be tried again
                    with suppress(Exception):
                        now_st = folder.lstat(name)
                        if (now_st.st_dev, now_st.st_ino) == (held.st_dev, held.st_ino):
                            _set_state(name, str(record[name].get("state") or MADE), {"file": list(_file_id(now_st))})
                    # marked now, before anything below can stop the delete (security read A of #2709)
                    note_overwritten(name, held, overwrite, kind)
                failed = KEPT_AFTER_OVERWRITE[overwrite] if overwrite else NOT_DELETED
                # the rewrite can take minutes: the name must still lead to the file it rewrote just before it goes
                try:
                    last = folder.lstat(name)
                except OSError as exc:
                    return {**out, "message": failed, "reason": exc.strerror or type(exc).__name__}
                if (last.st_dev, last.st_ino) != (held.st_dev, held.st_ino):
                    return {**out, "message": NOT_IDENTIFIED if overwrite is None else failed}
                if os.name != "posix":
                    # Row 591: Windows refuses to delete a file this process holds open (no share-delete): let it go first.
                    os.close(fd)
                    fd_open = False
                try:
                    folder.unlink(name)
                except OSError as exc:
                    # an overwritten copy that keeps its name is said as such; its mark (above) makes the next delete rewrite it again
                    return {**out, "message": failed, "reason": exc.strerror or type(exc).__name__}
                drop_overwritten(name)
            finally:
                if fd_open:
                    os.close(fd)
            after = _free_bytes(folder)
        finally:
            folder.close()
        with _LOCK:
            _OWN.pop(str(data_dir() / name), None)
        with suppress(Exception):
            _set_state(name, None)
        with suppress(Exception):
            from src.database import at_rest_state

            at_rest_state.forget_copy(data_dir() / name)  # R828 (4): its at-rest record entry goes with the file
    # R785: measured, not assumed: the drive's own free space, before the delete and after the file's last handle closed.
    freed = (after - before) if (before is not None and after is not None and after > before) else None
    if overwrite is not None:
        return {**out, "removed": True, "freed": freed, "overwritten": overwrite,
                "message": OVERWRITTEN if overwrite == "whole" else PARTIAL,
                "note": LIMIT_PLAIN if kind else LIMIT_UNREAD}
    return {**out, "removed": True, "freed": freed, "message": DELETED_FREED if freed else DELETED}


def encrypt_copy(name: str, ident: tuple[int, int], key: str) -> str:
    """Row 1497, second part: encrypt the safety copy ``name`` in place (:func:`src.database.encrypt_tool.encrypt_copy`), and let the
    record follow the file, so the rules for its removal stay as they were. A stop between the two, or a record that
    cannot be written, leaves an encrypted copy the record does not name: it is kept. A failed try that put the original back is followed
    too (its second name moved its change time). Only a copy the record identifies; ``OSError`` for any other. Returns its answer."""
    from src.database.encrypt_tool import encrypt_copy as encrypt

    with _DELETE_LOCK:
        record = read_record() or {}
        got = _recorded(record.get(name))
        folder = _open_folder()
        try:
            st = folder.lstat(name)
            if got is None or got[0] != _file_id(st) or (st.st_dev, st.st_ino) != ident:
                raise OSError("not the copy the record names")
            done = ""
            try:
                done = encrypt(data_dir() / name, key, ident)
            finally:
                try:
                    now = folder.lstat(name)
                    same = (now.st_dev, now.st_ino, now.st_size, now.st_mtime_ns) == (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)
                    if done or (same and _file_id(now) != got[0]):
                        _set_state(name, str(record[name].get("state") or MADE), {"file": list(_file_id(now))})
                except Exception as exc:  # noqa: BLE001 - what became of the file is the answer; the copy is kept, not named
                    log_failure(_LOG, "the record of a safety copy could not follow its encryption", exc, level=logging.WARNING)
        finally:
            folder.close()
        return done


def _marks() -> dict:
    got = (read_record() or {}).get(OVERWRITTEN_KEY)
    return got if isinstance(got, dict) else {}


def _matches_record(name: str, st: os.stat_result, recorded, sqlite_head: Callable[[], bool | None]) -> bool:
    """Whether ``st`` is the copy the record names: its whole identity, or, for a copy this app was rewriting (a mark on it),
    the same device, file number and size (a stop inside the rewrite moved its times before the record could follow;
    delta read B on e73f5b675). That looser match also needs first bytes that are not SQLite's header: the rewrite writes
    the first page first, so a SQLite header there is another file written in place under the name (read A on 5bad88759).
    ``sqlite_head`` reads them (True: SQLite's header) only when the looser match is needed."""
    want = tuple(recorded)
    if want == _file_id(st):
        return True
    mark = overwritten_before(name, st) if want[:3] == (st.st_dev, st.st_ino, st.st_size) else None
    if mark is None:
        return False
    head = sqlite_head()
    if head is False:
        return True
    # Row 1108: a ``pending`` mark left by a rewrite that never wrote (a stop between the mark and its first page): the head is
    # still SQLite's and the file's modification time is the one the record holds, so no write reached it since it was made. It
    # stays the copy (its change time may have moved, e.g. a chmod), never "unrecorded".
    # The record's modification time (a stat by name, as this one) is the witness; the mark's own times come from a handle, which
    # Windows can report differently (row 591), so they are not compared.
    return head is True and mark.get("outcome") == "pending" and want[3] == st.st_mtime_ns


def overwritten_before(name: str, st: os.stat_result) -> dict | None:
    """The mark :func:`note_overwritten` left for the file ``name`` when it is still that very file (``st``), else None.

    Matched on device, file number and size only: a file's times move for reasons of their own (a POSIX change time on a
    chmod or link change, Windows times read through another path, row 591), and a missed mark would let the rewritten first
    bytes read as "not SQLite" (security read A of #2709). The rewrite keeps the size. A delete through this app drops the
    mark; a safety copy's mark is also pruned once its file is gone. ``pending`` (a rewrite that started and was never seen to
    end) is read like ``partial``: the file is rewritten again and keeps what it was first said to be."""
    mark = _marks().get(name)
    if not isinstance(mark, dict):
        return None
    got = mark.get("file")
    if isinstance(got, list) and got[:3] == [st.st_dev, st.st_ino, st.st_size] and mark.get("outcome") in ("whole", "partial", "pending"):
        return mark
    return None


def _undo_pending(name: str, st: os.stat_result, prior: dict | None, plain: bool | None) -> None:
    """A rewrite that wrote nothing: the ``pending`` mark goes, and an earlier mark of the same file comes back as it was."""
    if prior is not None:
        note_overwritten(name, st, str(prior.get("outcome") or "partial"), plain)
    else:
        drop_overwritten(name)


def _marks_kept(got: Any, name: str, folder: Path) -> dict:
    """The marks without those of safety copies whose file is gone; a leftover beside a store elsewhere keeps its own until its delete.
    Its own function so no loop runs under the lock's ``with`` on the main thread (tests/test_loop_heads_reach.py)."""
    marks: dict = got if isinstance(got, dict) else {}
    return {k: v for k, v in marks.items() if k == name or not re.match(COPY_NAME, k) or (folder / k).exists()}


def note_overwritten(name: str, st: os.stat_result, outcome: str, plain: bool | None) -> bool:
    """Record that a delete is rewriting (``pending``, written just before the rewrite starts) or has rewritten (``whole`` or
    ``partial``, written as soon as the rewrite returns) the file ``name`` (``st``), so a stop at any point after the first
    byte is written leaves the mark (security reads of #2709); a delete that removes the file drops it, and a rewrite that
    wrote nothing takes its ``pending`` mark back. Never raises. Returns whether the mark is on the disk: a ``pending`` mark that
    cannot be written refuses the rewrite (nothing is changed), so random first bytes never stand without a mark (Opus read
    on 5bad88759); a later ``whole``/``partial`` mark that cannot be written leaves the ``pending`` one in place."""
    try:
        # row 1108: the import inside the try, so "never raises" holds
        from src.safety.file_lock import atomic_replace, file_lock

        path = _record_path()
        with file_lock(path):
            cur = _record_for_write()
            marks = _marks_kept(cur.get(OVERWRITTEN_KEY), name, path.parent)
            prev = marks.get(name) if isinstance(marks.get(name), dict) else {}
            # what a mark of an EARLIER file under this name said is not inherited (delta read A on e73f5b675)
            if prev and not (isinstance(prev.get("file"), list) and prev["file"][:3] == [st.st_dev, st.st_ino, st.st_size]):
                prev = {}
            # a partial pass is never upgraded by a later mark of the same file: "whole" only when this pass wrote it all
            marks[name] = {"file": list(_file_id(st)), "outcome": outcome,
                           "plain": prev.get("plain", plain) if prev else plain}
            cur[OVERWRITTEN_KEY] = marks
            atomic_replace(path, json.dumps(cur, sort_keys=True))
    except Exception:  # noqa: BLE001 - said to the caller
        return False
    return True


def drop_overwritten(name: str) -> None:
    """The file ``name`` is gone: its mark goes too. Never raises."""
    with suppress(Exception):
        # row 1108: the import inside, so "never raises" holds
        from src.safety.file_lock import atomic_replace, file_lock

        path = _record_path()
        with file_lock(path):
            cur = _record_for_write()
            marks = cur.get(OVERWRITTEN_KEY)
            if isinstance(marks, dict) and name in marks:
                marks.pop(name)
                atomic_replace(path, json.dumps(cur, sort_keys=True))


def header_kind(fd: int) -> bool | None:
    """True when the held file's first 16 bytes are SQLite's own header (plaintext), False when they are read and are not, None
    when they cannot be read. False is not by itself a claim of encryption (R821, R892); R1039 lets a ``.enc-`` leftover, a file
    an encryption wrote, be called encrypted from it, and only when no mark says this app overwrote it."""
    from src.database.connect import read_at

    try:
        head = read_at(fd, 16, 0)
    except OSError:
        return None
    if len(head) < 16:
        return None
    return head == b"SQLite format 3\x00"


def overwrite_before_delete(folder: Folder, name: str, held: os.stat_result) -> str:
    """Rewrite the file ``name`` in place (rows 1046/1048, R1039), through a read-write descriptor that must be the very file
    ``held`` describes, still with one name. ``"whole"`` when every byte was written, ``"partial"`` when the rewrite stopped
    after writing some, or the sentence that refuses the delete when nothing could be written (the file is then left as it
    is: a plaintext copy is never removed unwritten by this button). Never raises."""
    from src.safety.crypto_erase import rewrite_one_file

    try:
        wfd = folder.open_rw(name)
    except OSError:
        return NOT_OVERWRITTEN
    try:
        try:
            wst = os.fstat(wfd)
        except OSError:
            return NOT_OVERWRITTEN
        if (wst.st_dev, wst.st_ino) != (held.st_dev, held.st_ino) or not stat.S_ISREG(wst.st_mode) or wst.st_nlink != 1:
            return NOT_IDENTIFIED
        written, total, stop = rewrite_one_file(wfd, str(folder.path))
    finally:
        os.close(wfd)
    if stop is None:
        return "whole"
    return "partial" if written > 0 else NOT_OVERWRITTEN
