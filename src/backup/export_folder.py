"""The dated export folder — ``<dest>/YYYYMMDDHHMM_OpenOmniscience_Backup``.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

RULED (R5, amended by Q212 = c; Q210 = a; Q211 = a; Q213 = c). Until now an export
wrote its volumes straight into whatever directory the operator typed, with no
subfolder and no timestamp, so a second export into the same place refreshed the
first one in situ. The ruling replaces that with a dated folder per export:

  * ``YYYYMMDDHHMM`` in LOCAL time (Q210 = a) -- the clock the operator reads off
    their own machine when they look at the drive, not UTC. The cost is stated
    rather than hidden: two exports either side of a DST change can sort out of
    order once a year.
  * ``OpenOmniscience`` spelled out (Q212 = c), not the ``OOS`` token R5 first
    named. ONE constant holds it, which is a design choice and not a ruling -- the
    bulletin's own ``_OOS_`` names are NOT covered by Q212 and are deliberately
    left alone (brief S04-03 section 6).
  * ``_2``, ``_3`` ... on collision (Q211 = a), so a repeat sorts beside its
    sibling instead of overwriting it.
  * Every export is a NEW folder, so no export ever reuses a previous export's
    volumes (Q213 = c). That costs hours and gigabytes on every run and the panel
    says so; it buys a set whose bytes were all written by one pass.

THE ALLOCATION IS THE GUARANTEE, not the naming. ``mkdir()`` is called WITHOUT
``exist_ok``, which is an atomic exclusive create: the call either makes a folder
that did not exist a moment ago or raises. So this function can never hand back a
directory that already holds someone's backup -- not through a race between two
exports started in the same minute, and not through a name that happens to match a
folder the operator made themselves. Nothing here ever writes into, truncates or
deletes an existing path.
"""

from __future__ import annotations

import json
import logging
import os
import stat
from datetime import datetime
from pathlib import Path
from typing import Any

from src.monitoring import sentence
from src.monitoring.secret_scrub import exception_text, log_failure

_LOG = logging.getLogger(__name__)

#: The spelled-out token (Q212 = c). One constant so the rename the ledger still
#: expects for the app's name is one edit here.
BACKUP_FOLDER_TOKEN = "OpenOmniscience"

#: What the operator ASKED this export to hold, written into the dated folder the moment
#: it is allocated (the 2026-09-27 re-walk, J-1). The export's second phase -- the
#: large-data copy -- is started by the page once the corpus phase is done, so a page
#: reload between the two phases meant the copy never started, and nothing anywhere
#: remembered it had been asked for: the reopened dialog read "Backup complete" over a
#: folder with no models in it. With the request on the drive beside the backup,
#: :func:`src.backup.export_summary.export_facts` compares it with what is actually there
#: and names what is missing.
#:
#: R701 MADE IT THE RESUME CURSOR. It used to be "a record, never a gate: nothing reads it
#: to decide what to write". The export is now ONE server-side job
#: (:mod:`src.backup.export_job`) and the record carries the phase it is in
#: (``volumes``, ``folder``, ``done`` or ``cancelled``), so a resume -- in this process
#: or after a restart -- continues the phase the record names, in THIS folder, and never
#: allocates a second one. It still holds no secret: a resume of the volumes phase asks
#: the operator for the passphrase again.
REQUEST_NAME = "oo-export-request.json"
REQUEST_SCHEMA = "oo-export-request-1"

#: The phases the record can name (R701). ``volumes`` and ``folder`` are UNFINISHED: the
#: reopened panel offers «Resume export» for them. ``done`` and ``cancelled`` are not.
UNFINISHED_PHASES = ("volumes", "folder")
RECORD_PHASES = (*UNFINISHED_PHASES, "done", "cancelled")

#: ``YYYYMMDDHHMM_OpenOmniscience_Backup``. The suffix is part of the ruled name.
BACKUP_FOLDER_SUFFIX = "Backup"

#: Stop trying ordinals long before an operator could have made this many folders in
#: one minute. Hitting it means something is wrong with the destination (a filesystem
#: refusing creates for a reason that is not "it exists"), and a loop that never ends
#: is a worse answer than a named failure.
_MAX_ORDINAL = 500

_TIMESTAMP = "%Y%m%d%H%M"


class ExportFolderError(RuntimeError):
    """Raised when no dated export folder could be created at the destination."""


def folder_name(when: datetime | None = None, *, ordinal: int = 1) -> str:
    """``202609121045_OpenOmniscience_Backup``, ``..._2`` for the second that minute.

    ``when`` is a NAIVE local datetime (Q210 = a). Passing an aware one is accepted
    and its own clock is used verbatim -- the caller is then responsible for it being
    the clock they mean, because this function will not convert a timezone behind
    their back.
    """
    stamp = (when or datetime.now()).strftime(_TIMESTAMP)
    base = f"{stamp}_{BACKUP_FOLDER_TOKEN}_{BACKUP_FOLDER_SUFFIX}"
    n = int(ordinal or 1)
    return base if n <= 1 else f"{base}_{n}"


def is_export_folder_name(name: str) -> bool:
    """Whether ``name`` is one of our dated export folders.

    Used by the tests and by anything that wants to recognise a set on a drive; it
    is deliberately a NAME test only and says nothing about the folder's contents.
    """
    part = name.split("_")
    if len(part) not in (3, 4):
        return False
    stamp, token, suffix = part[0], part[1], part[2]
    if token != BACKUP_FOLDER_TOKEN or suffix != BACKUP_FOLDER_SUFFIX:
        return False
    if len(stamp) != 12 or not (stamp.isascii() and stamp.isdigit()):  # YYYYMMDDHHMM
        return False
    if len(part) == 3:
        return True
    return len(part[3]) <= 6 and part[3].isascii() and part[3].isdigit() and int(part[3]) >= 2


def allocate_export_folder(
    parent: str | os.PathLike[str], *, now: datetime | None = None
) -> Path:
    """Create and return a FRESH dated export folder under ``parent``.

    The returned path is guaranteed to have been empty the instant it was created,
    and no existing file or folder is read, written or removed to get there. Both
    export phases (the encrypted volumes and the copied large-data files) are handed
    this one path, so a single export is one folder.
    """
    base = Path(parent)
    try:
        base.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise ExportFolderError(sentence.said(
            "Cannot use destination {base}: {failure}",
            base=base,
            failure=sentence.judged(exception_text(exc, typed=False)),
        )) from None
    if not base.is_dir():
        raise ExportFolderError(sentence.said("{base} is not a folder.", base=base))
    when = now or datetime.now()
    first: str | None = None
    for ordinal in range(1, _MAX_ORDINAL + 1):
        candidate = base / folder_name(when, ordinal=ordinal)
        try:
            candidate.mkdir()  # EXCLUSIVE: never exist_ok -- see the module docstring
        except FileExistsError:
            continue
        except OSError as exc:
            # A real filesystem refusal (permissions, read-only drive, full disk).
            # Reported as itself rather than retried under another name, which would
            # spin _MAX_ORDINAL times and then blame the ordinals.
            first = exception_text(exc, typed=False)
            break
        return candidate
    if first is not None:
        raise ExportFolderError(sentence.said("Cannot create an export folder in {base}: {first}", base=base, first=sentence.judged(first)))
    raise ExportFolderError(
        sentence.said(
            "Cannot create an export folder in {base}: {when} and {value} numbered siblings already exist.",
            base=base,
            when=sentence.judged(folder_name(when)),
            value=_MAX_ORDINAL - 1,
        )
    )


def write_export_request(
    folder: str | os.PathLike[str],
    *,
    corpus: bool,
    categories: list[str],
    inside: bool = False,
    phase: str | None = None,
    verify_after_write: bool | None = None,
    lanes: bool = False,
) -> Path | None:
    """Record, inside a freshly allocated export folder, what the export was asked for.

    ``categories`` are the large-data categories the operator ticked; ``inside`` says
    they ride INSIDE the encrypted artifact rather than being copied beside it, in
    which case no separate copy is owed. Only known categories are kept, in the order
    given, so a stray value from a client can never name a member that does not exist.

    ``phase`` (R701) is where the export job is: see :data:`RECORD_PHASES`. Left out
    (the older ``/export-folder`` caller), the record names no phase, which reads as
    unknown rather than finished. ``verify_after_write`` is recorded so a resume after a
    restart re-applies the choice the export started with; it is a flag, never a secret.

    NEVER RAISES. The record is an aid to reporting, not part of the backup: a drive
    that refuses this small write will refuse the volumes a moment later, and that
    failure is the one worth reporting. Returns the path, or ``None`` when it could
    not be written (logged).
    """
    from src.backup.folder_backup import _CATEGORIES

    d = Path(folder)
    seen: list[str] = []
    for c in categories or []:
        if c in _CATEGORIES and c not in seen:
            seen.append(c)
    record = {
        "schema": REQUEST_SCHEMA,
        "requested_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "corpus": bool(corpus),
        "categories": seen,
        "inside": bool(inside) and bool(corpus) and bool(seen),
        # R729: the living-source stores ride inside the corpus artifact, so only with it.
        "lanes": bool(lanes) and bool(corpus),
    }
    if phase in RECORD_PHASES:
        record["phase"] = phase
    if verify_after_write is not None:
        record["verify_after_write"] = bool(verify_after_write)
    return _write_record(d, record)


def update_export_phase(folder: str | os.PathLike[str], phase: str) -> Path | None:
    """Move the record's resume cursor to ``phase`` (R701), keeping what the export asked for.

    The record is REBUILT from the keys this module writes, read back through
    :func:`read_export_request` -- never re-dumped from the file as found. The folder sits
    on an external drive, so anyone who can write that drive can plant keys in it, and a
    resume would otherwise copy them through. A folder with no readable record gets none:
    inventing one here would claim to know what the export was asked for. NEVER RAISES,
    like :func:`write_export_request`.
    """
    if phase not in RECORD_PHASES:
        return None
    d = Path(folder)
    req = read_export_request(d)
    if req is None:
        return None
    record: dict[str, Any] = {
        "schema": REQUEST_SCHEMA,
        "requested_at": req["requested_at"],
        "corpus": req["corpus"],
        "categories": list(req["categories"]),
        "inside": req["inside"] and req["corpus"] and bool(req["categories"]),
        "lanes": req["lanes"] and req["corpus"],
        "phase": phase,
    }
    if req["verify_after_write"] is not None:
        record["verify_after_write"] = req["verify_after_write"]
    return _write_record(d, record)


def _write_record(d: Path, record: dict[str, Any]) -> Path | None:
    """Write the record through a temp file, atomically, and NEVER through a link.

    R701 rewrites the record in an EXISTING folder on a drive someone else may write to.
    ``Path.write_text`` follows a symlink, so a ``.oopart`` planted as a link to any file
    this process can write turned «Resume export» into an overwrite of that file (the
    security re-read of baf4f4938). So: a record path that is a link is refused; a
    leftover temp file -- link or not -- is unlinked (removing a link never touches its
    target); and the temp file is created EXCLUSIVELY and, where the platform has it,
    with ``O_NOFOLLOW``, so a link planted in between makes the create fail rather than
    write through it."""
    p = d / REQUEST_NAME
    tmp = d / (REQUEST_NAME + ".oopart")
    if p.is_symlink():
        _LOG.warning("export folder: the request record in the chosen folder is a link; it was not rewritten")
        return None
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    try:
        if tmp.is_symlink() or tmp.exists():
            tmp.unlink()
        fd = os.open(tmp, flags, 0o644)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(record, indent=2))
        os.replace(tmp, p)
    except OSError as exc:
        log_failure(_LOG, "export folder: could not record the request in the chosen folder", exc, level=logging.WARNING, quotes_input=True)
        return None
    return p


#: The largest record this module reads back. It writes a few hundred bytes; anything far
#: bigger was not written here.
_RECORD_MAX_BYTES = 64 * 1024


def _read_small_regular(p: Path) -> str | None:
    """The text of ``p`` when it is a REGULAR file of at most :data:`_RECORD_MAX_BYTES`, else None.

    The folder sits on a drive anyone may write to, and the record is read under the
    export's lock and the shared restore marker's: a FIFO planted in its place made the
    read wait forever, and every restore and status call with it (the round-3 security
    read). So: never through a link (``O_NOFOLLOW``), never blocking on open
    (``O_NONBLOCK``: a FIFO opens at once), and only once ``fstat`` of what was OPENED says
    it is a regular file of a sane size -- the check is on the file read, not on a name
    that could be swapped between a look and the read."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    try:
        if p.is_symlink():
            return None  # a record we never write: what was asked for is unknown, not whatever it points at
        fd = os.open(p, flags)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > _RECORD_MAX_BYTES:
            return None
        data = os.read(fd, _RECORD_MAX_BYTES + 1)
    except OSError:
        return None
    finally:
        os.close(fd)
    if len(data) > _RECORD_MAX_BYTES:
        return None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return None


def read_export_request(folder: str | os.PathLike[str]) -> dict[str, Any] | None:
    """The request recorded by :func:`write_export_request`, or ``None``.

    ``None`` for a folder written before the record existed, or one whose record is
    unreadable: in both cases what was asked for is UNKNOWN, which the caller must
    report as unknown rather than as "nothing was asked for".
    """
    text = _read_small_regular(Path(folder) / REQUEST_NAME)
    if text is None:
        return None
    try:
        raw = json.loads(text)
    except ValueError:
        return None
    if not isinstance(raw, dict) or raw.get("schema") != REQUEST_SCHEMA:
        return None
    from src.backup.folder_backup import _CATEGORIES

    # Only the categories this app knows, as the writer keeps (R701): the record sits on an
    # external drive and is editable there, and it is now a resume cursor -- a stray name
    # read back would reach the folder job, which widens a list of unknown names to EVERY
    # category.
    cats = raw.get("categories")
    known: list[str] = []
    for c in cats if isinstance(cats, list) else []:
        if isinstance(c, str) and c in _CATEGORIES and c not in known:
            known.append(c)
    return {
        "corpus": bool(raw.get("corpus")),
        "categories": known,
        "inside": bool(raw.get("inside")),
        # R729; absent (False) in a record written before the living-source stores could ride.
        "lanes": raw.get("lanes") is True,
        "requested_at": raw["requested_at"][:64] if isinstance(raw.get("requested_at"), str) else None,
        # R701: the resume cursor; None for a record written before the export was one job.
        "phase": raw.get("phase") if raw.get("phase") in RECORD_PHASES else None,
        "verify_after_write": raw.get("verify_after_write") if isinstance(raw.get("verify_after_write"), bool) else None,
    }
