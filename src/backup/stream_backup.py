"""The oo-volumes-2 STREAMING backup engine — P0.1 backup-at-scale (2026-07-09).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

WHY (the 2026-07-09 field event): the previous large-backup path materialized the
WHOLE corpus twice before a single volume was written — a disposable PLAINTEXT
snapshot (decrypt-the-world; an at-rest-encryption violation while staged) and an
oo-backup-2 zip of it — and its Reed-Solomon parity then loaded the whole volume
set into RAM. At the field's 11.7 GB corpus on a 10 GB VM that is a guaranteed
OOM ON THE VERY PATH MEANT TO SAVE THE CORPUS. This engine replaces the container
so that NO step ever holds or writes a whole-corpus copy:

  * MEMBER-STREAMED: each artifact member (corpus, custody, state files, logs,
    annotations, keys, the signed oo-backup-2 manifest) is sliced and encrypted
    DIRECTLY into independently-authenticated OOENC2 volumes. There is no zip.
  * THE CORPUS IS NEVER DECRYPTED AT BACKUP TIME: the live database FILE is
    streamed as-is (raw SQLCipher bytes when the store is encrypted), inside a
    single writer-gate window after a WAL checkpoint — a consistent snapshot with
    ZERO staging disk and bounded RAM (one 4 MiB chunk at a time). A plaintext
    store streams its plaintext bytes; the OOENC2 volume envelope is the at-rest
    protection either way.
  * INCREMENTAL: every volume records the SHA-256 of its plaintext slice, so a
    re-run against the same destination re-emits ONLY changed volumes (checksum
    compared, never size/mtime — a same-length slice with different bytes always
    re-emits). Unchanged SQLCipher pages keep their ciphertext bytes on disk, so
    an append-mostly corpus reuses most volumes. Reuse of an on-disk volume is
    itself checksum-verified against the manifest before it is trusted.
  * RESUMABLE = the same mechanism: an interrupted run leaves its finished
    volumes plus ``volumes.building.json`` (an interim entry log) and NO final
    manifest — so a partial set can never be mistaken for a good backup — and the
    next run re-hashes every slice against the CURRENT database state inside one
    gate window, reusing what still matches and re-emitting the rest. Every
    completed manifest therefore describes ONE consistent database state, never a
    mix of two.
  * PASSPHRASE-BOUND REUSE: the manifest carries a ``key_check`` token; volumes
    written under a different passphrase are never mixed into a new set (a run
    with a new passphrase re-emits everything, stated in the summary notes).
  * VERIFIABLE: :func:`verify_stream_backup` checks the Ed25519-signed volume
    manifest, every data + parity volume checksum and the member/slice structure
    WITHOUT decrypting anything; given the passphrase it additionally
    stream-decrypts every volume into a hash sink (nothing written to disk) and
    cross-checks the signed inner envelope. It names exactly which volumes are
    bad and whether parity can still recover them.

RESTORE: volumes are verified (+ parity-recovered), then stream-decrypted member
by member into a staging dir. An encrypted corpus/custody member is converted to
the plaintext copy the additive merge engine requires — the ONLY point where
plaintext touches disk, inside the transient ``.restore-*`` staging the janitor
reclaims — using the corpus's OWN passphrase (tried in order: the explicit
``corpus_passphrase``, the live unlocked key, the backup passphrase). The merge
itself stays byte-for-byte the additive-only engine (nothing replaced, ever).

HONESTY: the writer gate is HELD while the corpus member streams (that is the
consistency guarantee), so collection writes pause for the duration — reported
as ``gate_held_s`` in the summary and as the "corpus (writes paused)" phase,
never hidden. All wall times and byte counts in the summary are measured.

A BACKUP NEVER CARRIES A RESIDUAL WRITE-AHEAD LOG (2026-10-01). The live file is
streamed only when it alone is a complete image: every committed frame of the
log is in the main file (the checkpoint's own result row says so, not the size
of the ``-wal`` file). When a long reader keeps frames only in the log, the
corpus is COPIED first through SQLite's own read-transaction snapshot onto the
destination drive, the copy is sized and refused for before it is made, and the
member streams from the copy; the summary reports the copy's seconds and bytes
beside ``gate_held_s``. Old archives that carry a ``corpus-wal`` member still
restore (the restore side is unchanged).
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import math
import os
import re
import secrets
import shutil
import stat
import threading
import time
import unicodedata
from collections.abc import Callable, Iterable, Iterator
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any, BinaryIO

from src.monitoring import sentence, storage_events
from src.monitoring.secret_scrub import log_failure
from src.shared_text import said

if TYPE_CHECKING:  # runtime import stays lazy (artifact <-> stream_backup seam)
    from src.backup.artifact import StagedArtifact
    from src.backup.folder_backup import OneFolder

from src.backup.hf_layout import HF_LAYOUT
from src.backup.manifest_file import read_manifest_json
from src.backup.regular_file import _NAME_SURROGATE, create_new, replace_with
from src.backup.segment_members import is_segment_member
from src.backup.volumes import (
    MANIFEST_MAX_BYTES as VOLUMES_MANIFEST_MAX_BYTES,
)
from src.backup.volumes import (
    MANIFEST_NAME,
    VOLUME_SIZE_DEFAULT,
    RepeatedFieldManifest,
    VolumeError,
    VolumeStopped,
    _digest_matches,
    _plain_volume_name,
    listed_bytes,
    load_manifest,
    member_in_use,
    verify_volume_set,
    volume_expectation,
)
from src.paths import data_dir
from src.safety import process_owner as _process_owner
from src.safety.crypto import (
    EncryptionError,
    decrypt_bytes,
    decrypt_stream,
    encrypt_bytes,
    encrypt_stream_to_hashed,
    stream_key_opens_or_digest,
)
from src.utils.interrupts import kept
from src.utils.unique_json import (
    REPEATED_FIELD,
    RepeatedFieldError,
    gives_a_field_twice,
    loads_unique,
)

_LOG = logging.getLogger("backup.stream")

STREAM_KIND = "oo-volumes-2"
BUILDING_NAME = "volumes.building.json"
_BUILDING_KIND = "oo-volumes-2-building"
#: A run's mark in the names of the volumes it writes (``secrets.token_hex(3)``, :func:`_vol_name`).
_RUN_TOKEN = re.compile(r"[0-9a-f]{6}")
_VOLUME_FILE = re.compile(r"vol-[0-9a-f]{12}-[0-9]{5,}-([0-9a-f]{6})\.ooenc(?:\.oopart)?")
#: More than any build records: a log with more was not written by one, and is not followed.
_MOST_TOKENS, _MOST_PARITY_FILES = 10_000, 1_000
_PARITY_FILE = re.compile(r"par-[0-9]{5}\.oopar(?:\.oopart)?")
_CHUNK = 4 * 1024 * 1024
_KEY_CHECK_PLAINTEXT = b"oo-volumes-2 key check"
#: How long the in-window drain waits for a reader to leave before the corpus is copied
#: instead. It protects ONE case: a transient reader. Up to this many seconds of paused
#: writers spare a copy of minutes when the reader goes away; against a persistent reader the
#: whole wait buys nothing (src/scheduler/hygiene.py measured a pinned TRUNCATE returning the
#: same busy flag after the full timeout), which is why a free PASSIVE step runs first and a
#: reader that only holds the END of the log never spends it. Chosen, not measured.
_CHECKPOINT_WAIT_S = 30.0
_SAFE_ID = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

_COMMITMENT_METHOD = (
    "sha256-chain-v1: sha256 over the per-article "
    "sha256(canonical_bytes({id,hash})) leaves in hash order (streamed, O(1) memory)"
)


# --------------------------------------------------------------------------- #
#  Active-staging registry (Z4): the janitor must NEVER sweep a live job's dirs.
# --------------------------------------------------------------------------- #
_ACTIVE_STAGING: set[str] = set()
_ACTIVE_LOCK = threading.Lock()


@contextmanager
def active_staging(path: Path | str) -> Iterator[None]:
    """Mark ``path`` as belonging to a RUNNING backup/restore job for the duration."""
    key = str(Path(path).resolve())
    try:
        with _ACTIVE_LOCK:  # inside the try: an interrupt after the add and before the yield still reaches the discard below (R171)
            _ACTIVE_STAGING.add(key)
        yield
    finally:
        with _ACTIVE_LOCK:
            _ACTIVE_STAGING.discard(key)


def register_active_staging(path: Path | str) -> None:
    """Mark ``path`` as a live job's staging until :func:`unregister_active_staging`, for a job whose life does not fit one ``with`` block
    (the backup route's snapshot directory is made in a request thread and removed when the response ends, on another)."""
    key = str(Path(path).resolve())
    with _ACTIVE_LOCK:
        _ACTIVE_STAGING.add(key)


def unregister_active_staging(path: Path | str) -> None:
    """Undo :func:`register_active_staging`. Idempotent."""
    key = str(Path(path).resolve())
    with _ACTIVE_LOCK:
        _ACTIVE_STAGING.discard(key)


def any_active_staging() -> bool:
    """Whether any backup, restore or snapshot job has staging registered right now (row 428: a safety copy is never
    deleted while one runs)."""
    with _ACTIVE_LOCK:
        return bool(_ACTIVE_STAGING)


def is_active_staging(path: Path | str) -> bool:
    """True when ``path`` is (or lives inside) a registered live job's staging."""
    s = str(Path(path).resolve())
    with _ACTIVE_LOCK:
        return any(s == a or s.startswith(a + os.sep) for a in _ACTIVE_STAGING)


#: ``.oo-backup-`` is the directory the ``GET /api/database/backup`` route writes its plaintext snapshot into (``src.api.database``,
#: whose ``_BACKUP_DIR_PREFIX`` must stay in this tuple: a test pins it). It is swept here as well as by the route, because the route
#: sweeps only when someone asks for the next backup, and a snapshot a KILL left (SIGKILL, power; an exit hook runs nothing then)
#: is a full plaintext copy of the corpus that would otherwise stay until then (0.5.1 item 40).
#: R829 (B): the name start of every restore's private staging folder, and of an import group's (``import_queue``).
RESTORE_STAGING_PREFIX = ".restore-"
#: R829 (B): the mode every file a restore writes into its staging is created with (owner read and write only).
STAGING_FILE_MODE = 0o600


def make_restore_staging(root: Path | str, prefix: str = RESTORE_STAGING_PREFIX) -> Path:
    """A fresh private folder for a restore's staging, inside ``root`` (R829 B, R799's treatment).

    ``mkdtemp`` makes it atomically under a new, unpredictable name, mode 0700 (owner only) on POSIX, and on Windows with
    the Python this app requires, an owner-only folder as well. It never reuses or enters a folder that is already there.
    The staging holds the decrypted members and, until the keyed staging of R829 (A) lands, a plaintext copy of the
    incoming corpus, so no other local user may list or read it, whatever the data folder's own mode is."""
    import tempfile

    Path(root).mkdir(parents=True, exist_ok=True)  # as the named staging's ``mkdir(parents=True)`` did for a given root
    return Path(tempfile.mkdtemp(prefix=prefix, dir=str(root)))


def private_mkdirs(path: Path) -> None:
    """``path.mkdir(parents=True, exist_ok=True)`` for a folder INSIDE a private staging: each folder it makes is 0700
    (R829 B). ``Path.mkdir(parents=True)`` gives the mode to the last folder only, so the missing parents are made one by
    one, outermost first. ``mkdir``'s mode is filtered by the umask, which can only remove bits, so 0700 stays 0700 or
    less."""
    missing: list[Path] = []
    p = path
    while not p.exists():
        missing.append(p)
        if p.parent == p:
            break
        p = p.parent
    for d in reversed(missing):
        d.mkdir(mode=0o700, exist_ok=True)


def _sweepable_restore_staging(p: Path) -> bool:
    """R829 (B): may the boot sweep remove ``p``, a ``.restore-*`` entry of the folder it sweeps?

    Only a REAL folder (looked at without following a link: a link or a junction named like ours is never followed, and
    never removed by this sweep) owned by the user the app runs as. On a system without numeric owners (Windows) the
    owner cannot be compared; the folder is then the app's own by its private ACL and its place in the data folder, and
    a reparse point is still never followed. Never raises."""
    st = _real_folder(p)
    if st is None:
        return False
    getuid = getattr(os, "getuid", None)
    if getuid is not None and st.st_uid != getuid():
        _LOG.warning("backup: a temporary folder owned by another user was left as it is")
        return False
    return True


def _real_folder(p: Path) -> os.stat_result | None:
    """``p``'s own record when it is a real folder, looked at without following a link; ``None`` for anything else. Never raises."""
    try:
        st = os.lstat(p)
    except OSError:
        return None
    if not stat.S_ISDIR(st.st_mode):
        return None
    if int(getattr(st, "st_reparse_tag", 0) or 0) & _NAME_SURROGATE:
        return None  # a junction, a mount point or a link (Windows ``lstat`` reports a junction as a folder)
    return st


def _remove_staging_tree(p: Path) -> bool:
    """Remove a staging folder without following any link inside it or at its own name, and say whether it is gone.

    On Linux and macOS ``shutil.rmtree`` walks by descriptor and refuses a link at the top
    (``rmtree.avoids_symlink_attacks``); a POSIX Python without it removes nothing here, and the folder is left for a
    later sweep. On Windows the flag is False and the walk is by name: it refuses a link or a junction at the top and
    removes a link or a junction inside as an entry, never entering it. What it cannot rule out there is the top name
    being swapped for a junction during the walk, which needs write access to the data folder, so the same user or an
    administrator: accepted. Never raises."""
    if not getattr(shutil.rmtree, "avoids_symlink_attacks", False) and os.name != "nt":
        _LOG.warning("backup: a restore staging folder was left for a later start (no link-safe removal on this system)")
        return False
    shutil.rmtree(p, ignore_errors=True)
    return not os.path.lexists(p)


_TEMP_DIR_PREFIXES = (".bak-build-", ".restore-", ".oo-backup-")
#: The dirs whose owner writes a marker (:func:`write_owner_marker`), so a dead owner's leftover is told from a live job's at once.
#: A restore's ``.restore-*`` staging holds decrypted volumes and the plaintext corpus, so a crash's leftover goes at the next start, not
#: after a day (R686).
_OWNER_MARKED_PREFIXES = (".bak-build-", ".oo-backup-", ".restore-")
_TEMP_FILE_SUFFIXES = (".oopart", ".reassembling")
_OWNER_MARKER = ".owner.json"
_DESTS_FILE = "backup-temp-dests.json"
_DESTS_KEEP = 16
_DESTS_LOCK = threading.Lock()  # the export thread and the boot sweep both rewrite the file
# How many times each destination has been remembered in this process (under ``_DESTS_LOCK``): a
# sweep that found a drive empty drops it only if no export remembered it again since.
_DESTS_SEQ: dict[str, int] = {}


def _machine_tag() -> str | None:
    """This machine's tag (see :func:`src.safety.process_owner.machine_tag`)."""
    return _process_owner.machine_tag()


def write_owner_marker(staging: Path) -> None:
    """Record WHICH process made this staging dir (pid + its start time), so a sweep can tell
    a dead owner's leftover from a live job's dir without waiting a day. A backup that made a
    temporary copy of the corpus and then crashed left 8 to 40 GB on the user's drive, and the
    24 h age rule meant a retry within a day was refused for lack of the very space it held.
    Written for a streamed backup's ``.bak-build-*`` dir and for the snapshot route's ``.oo-backup-*``
    dir (0.5.1 item 40). Best-effort: a dir without a marker keeps the age rule."""
    try:
        from src.safety.file_lock import atomic_replace

        record = _process_owner.owner_record()
        if record:
            atomic_replace(staging / _OWNER_MARKER, json.dumps(record), fsync=False)
    except Exception as exc:  # noqa: BLE001 - the age rule still covers a dir with no marker
        log_failure(_LOG, "backup: could not write the staging owner marker", exc, level=logging.DEBUG)


def _owner_state(staging: Path) -> str:
    """``"alive"`` / ``"dead"`` for a dir whose marker names a process on THIS machine,
    ``"unknown"`` for a dir with no readable marker, a marker from another machine (a shared
    drive: its pid means nothing here, and the hostname alone does not tell machines apart, so the
    machine tag is compared too when both sides have one) or the marker of THIS process itself
    (a live job of it is protected by the registry; then only the age rule applies). A recycled pid
    is told apart by the process start time recorded beside it, and that includes this process's own
    pid: a container or a service that is given the same pid at every start finds its dead
    predecessor's marker naming the same pid with another start time, and that is a dead owner."""
    return _process_owner.record_state(_owner_marker(staging), machine=_machine_tag())


def _owner_marker(staging: Path) -> dict[str, Any]:
    """The owner marker of a staging folder, ``{}`` when there is none this app can have written. The folder may be on a drive that
    anyone wrote to, so a link, a pipe, a file of more than 4 KB or a deeply nested one is not read as a marker (row 1331)."""
    from src.backup.manifest_file import read_manifest_json

    data = read_manifest_json(staging / _OWNER_MARKER, 4096)
    return data if isinstance(data, dict) else {}


def remember_snapshot_destination(dest: Path | str) -> None:
    """Remember a destination that was given a temporary copy of the corpus, in the data dir, so
    the boot janitor can sweep a crash's leftover there even if the user never exports to that
    drive again (:func:`sweep_remembered_destinations`). Best-effort, bounded."""
    try:
        path = data_dir() / _DESTS_FILE
        d = str(Path(dest).resolve())
        with _DESTS_LOCK:
            try:
                known = [str(x) for x in json.loads(path.read_text(encoding="utf-8"))]
            except (OSError, ValueError, TypeError):
                known = []
            known = [d] + [x for x in known if x != d]
            _DESTS_SEQ[d] = _DESTS_SEQ.get(d, 0) + 1
            _write_json_atomic(path, known[:_DESTS_KEEP])
    except Exception as exc:  # noqa: BLE001 - a missed entry costs only the next-export sweep
        log_failure(_LOG, "backup: could not remember the snapshot destination", exc, level=logging.DEBUG)


def sweep_remembered_destinations() -> int:
    """Boot janitor for a crash that left a temporary corpus copy on a backup drive: sweep each
    remembered destination (dead-owner dirs at once, unmarked ones by age), drop the ones that
    hold nothing more, and SKIP a destination that is not mounted (kept for later). Returns the
    number of staging dirs removed."""
    path = data_dir() / _DESTS_FILE
    try:
        known = [str(x) for x in json.loads(path.read_text(encoding="utf-8"))]
    except (OSError, ValueError, TypeError):
        return 0
    removed, done = 0, {}
    for d in known:
        root = Path(d)
        if not root.is_dir():
            continue  # an unmounted drive: kept, look again at the next boot
        with _DESTS_LOCK:
            seen_seq = _DESTS_SEQ.get(d, 0)
        try:
            removed += sweep_stale_backup_temps(root)
            left = any(
                p.is_dir() and p.name.startswith(".bak-build-") for p in root.iterdir()
            )
        except Exception as exc:  # noqa: BLE001 - one odd drive never keeps the ones after it from being swept (row 1331)
            log_failure(_LOG, "backup: a remembered destination could not be swept", exc, level=logging.WARNING)
            left = True
        if not left:
            done[d] = seen_seq
    if done:
        # Re-read under the lock and drop only what THIS sweep emptied: an export that remembered
        # a new drive while the sweep ran (it can take minutes on a slow mount) keeps its entry,
        # and so does a drive an export remembered AGAIN after the sweep had found it empty (its
        # staging dir is live, and a crash would leave it with no entry to be swept from).
        try:
            with _DESTS_LOCK:
                try:
                    now = [str(x) for x in json.loads(path.read_text(encoding="utf-8"))]
                except (OSError, ValueError, TypeError):
                    now = []
                keep = [x for x in now if x not in done or _DESTS_SEQ.get(x, 0) != done[x]]
                if keep != now:
                    _write_json_atomic(path, keep)
        except Exception as exc:  # noqa: BLE001
            log_failure(_LOG, "backup: could not update the remembered destinations", exc, level=logging.DEBUG)
    return removed


def sweep_neighbour_exports(dest: Path | str, *, should_stop: Callable[[], bool] | None = None) -> list[str]:
    """Row 1331: the build folders that interrupted exports left in the OTHER dated export folders beside ``dest``. Up to 0.6.0 such a
    folder could hold the signing key and the annotations in clear, and nothing ever looked for it: each export makes its own dated folder.

    One level deep, and only in folders that carry an export's own dated name. A build folder is removed only when
    :func:`_provably_our_leftover` says so; nothing is followed through a link. Any other one is left as it is and returned, to be named
    to the person, except one that a live export of this computer is using. A Stop ends the look early. Never raises."""
    own = Path(dest).resolve()
    left: list[str] = []
    try:
        from src.backup.export_folder import is_export_folder_name

        if not is_export_folder_name(own.name):
            return []
        for folder in _entries(own.parent):
            if should_stop is not None and should_stop():
                break
            # the owner of the dated folder does not matter here: a mount can show everything as another user's
            if folder == own or not is_export_folder_name(folder.name) or not _real_folder(folder):
                continue
            for p in _entries(folder):
                if p.name.startswith(".bak-build-") and _stays(p):
                    left.append(_shown_path(p))
    except Exception as exc:  # noqa: BLE001 - a look at older exports never costs the person this one
        log_failure(_LOG, "backup: the older exports on the drive could not be looked at", exc, level=logging.WARNING)
    return left


def _stays(p: Path) -> bool:
    """Whether a neighbour's build folder is still there and to be named: neither removed now nor in use by a live export of this computer."""
    if is_active_staging(p):
        return False
    if not _sweepable_restore_staging(p):
        return True
    state = _owner_state(p)
    return state != "alive" and not (state == "dead" and _provably_our_leftover(p) and _remove_staging_tree(p))


def _provably_our_leftover(staging: Path) -> bool:
    """Whether the marker of a dead owner names THIS computer by its machine tag (a host name alone is no proof). Two computers made from
    one disk image share that tag too, and are told apart only by their boot: a marker of another boot counts as a leftover once nothing
    in the folder has changed for a day."""
    data, tag = _owner_marker(staging), _machine_tag()
    if tag is None or data.get("machine") != tag:
        return False
    if data.get("boot_id") is not None and data.get("boot_id") == _process_owner.boot_id():
        return True
    try:
        newest = max(p.lstat().st_mtime for p in (staging, *staging.rglob("*")))
    except OSError:
        return False
    return newest < time.time() - 24 * 3600


def _shown_path(p: Path) -> str:
    """A path for the page and the summary file: a character that cannot be shown there, or that ends a code span, is written as its
    escape, so that a name on somebody's drive neither breaks the file nor adds text of its own to it."""
    return "".join(c if (c.isprintable() or unicodedata.category(c) == "Zs") and c != "`" else f"\\x{ord(c):02x}" for c in str(p))


def _entries(folder: Path) -> list[Path]:
    try:
        return sorted(folder.iterdir())
    except OSError:
        return []


_REMEMBERED_SWEEP_LOCK = threading.Lock()
_REMEMBERED_SWEEP: threading.Thread | None = None


def sweep_remembered_destinations_in_background() -> threading.Thread | None:
    """Run :func:`sweep_remembered_destinations` on a daemon thread, one at a time.

    On its own thread because the first thing it does to a destination is ask whether it is there,
    and a backup drive that is a stale network mount can hold that one call for minutes: the boot
    path and the maintenance pass that call the janitor must never wait on somebody else's drive.
    Returns the thread (``None`` when a sweep is already running), so a test can join it. A mount
    that never answers holds that one thread, and with it every later sweep, until the process
    ends; being a daemon it never delays the exit."""
    global _REMEMBERED_SWEEP
    with _REMEMBERED_SWEEP_LOCK:
        if _REMEMBERED_SWEEP is not None and _REMEMBERED_SWEEP.is_alive():
            return None

        def run() -> None:
            try:
                n = sweep_remembered_destinations()
                if n:
                    _LOG.info("backup: removed %d leftover temporary copy dir(s) from a backup drive", n)
            except Exception as exc:  # noqa: BLE001 - a janitor never takes anything down
                log_failure(_LOG, "backup: the remembered-destination sweep failed", exc, level=logging.WARNING)

        t = threading.Thread(target=run, name="oo-backup-remembered-sweep", daemon=True)
        _REMEMBERED_SWEEP = t
        t.start()
        return t


def sweep_stale_backup_temps(root: Path | str, *, max_age_hours: float = 24.0) -> int:
    """Remove ORPHANED backup/restore temps under ``root`` (non-recursive):
    ``.bak-build-*`` / ``.restore-*`` staging dirs, the backup route's ``.oo-backup-*``
    snapshot dirs, and ``*.oopart`` / ``*.reassembling`` files older than ``max_age_hours``.
    A LIVE job's paths are protected twice over — the active-staging registry and the age
    guard (a dir being written has a fresh mtime). A ``.bak-build-*`` or ``.oo-backup-*`` dir
    that carries an owner marker is judged by its OWNER instead: a dead owner's leftover goes
    at once whatever its age, a live owner's dir stays. Never touches volumes, manifests or the
    resume log (``volumes.building.json``). Returns the number removed."""
    rootp = Path(root)
    if not rootp.is_dir():
        return 0
    removed = 0
    cutoff = time.time() - max_age_hours * 3600
    try:
        entries = list(rootp.iterdir())
    except OSError:  # pragma: no cover - unreadable root
        return 0
    for p in entries:
        try:
            if is_active_staging(p):
                continue
            restore = p.name.startswith(RESTORE_STAGING_PREFIX)
            if restore and not _sweepable_restore_staging(p):
                continue  # R829 (B): a link, a junction, a file or another user's folder is never removed here
            if p.is_dir() and p.name.startswith(_TEMP_DIR_PREFIXES):
                owner = _owner_state(p) if p.name.startswith(_OWNER_MARKED_PREFIXES) else "unknown"
                if owner == "alive":
                    continue
                if owner == "dead":
                    if restore:
                        removed += 1 if _remove_staging_tree(p) else 0
                        continue
                    shutil.rmtree(p, ignore_errors=True)
                    removed += 0 if p.exists() else 1  # a read-only drive removes nothing
                    continue
                # A dir's own mtime can stay old while files are written INSIDE it —
                # age-guard on the newest entry within, so a live tree is never swept.
                newest = p.stat().st_mtime
                for sub in p.rglob("*"):
                    try:
                        # a restore staging's entries are dated as themselves: a link inside is never followed (R829 B)
                        newest = max(newest, (sub.lstat() if restore else sub.stat()).st_mtime)
                    except OSError:  # pragma: no cover
                        continue
                if newest < cutoff:
                    if restore:
                        removed += 1 if _remove_staging_tree(p) else 0
                        continue
                    shutil.rmtree(p, ignore_errors=True)
                    removed += 0 if p.exists() else 1
            elif p.is_file() and p.name.endswith(_TEMP_FILE_SUFFIXES) and p.stat().st_mtime < cutoff:
                p.unlink(missing_ok=True)
                removed += 1
        except OSError:  # pragma: no cover - fs race; janitor is best-effort
            continue
    return removed


# --------------------------------------------------------------------------- #
#  Small helpers
# --------------------------------------------------------------------------- #
def _write_json_atomic(path: Path, payload: Any) -> None:
    # The destination's manifests are written here: a link planted at the temporary name is removed, never written through,
    # and the rename replaces a link at the final name itself (row 313).
    replace_with(path, json.dumps(payload, indent=1, ensure_ascii=False).encode("utf-8"), tmp=path.with_name(path.name + ".tmp"))


#: Matched with ``fullmatch``: ``$`` also matches before a final newline, so ``^...$`` with ``match`` let ``"v1\n"`` through.
_SAFE_VOL_NAME = re.compile(r"[A-Za-z0-9._-]+")


def _require_safe_member_name(name: str) -> None:
    """Member names come from a manifest ANYONE can self-sign — the reassembly
    must never write outside its staging dir (the zip path's _safe_extract
    equivalent). Absolute paths, drive letters and '..' refuse. A "\\" is read as "/" first (``artifact.member_name``): builds before
    row 109 named a Windows backup's annotations and keys with it, and the name is judged as it will be written, so a "\\" can
    never hide a '..' or a drive."""
    from src.backup.artifact import member_name, member_segment_is_safe

    name = member_name(name)
    p = PurePosixPath(name)
    if (
        not name
        or p.is_absolute()
        or Path(name).is_absolute()
        or ".." in p.parts
        or name.startswith("/")
        or not all(member_segment_is_safe(seg) for seg in name.split("/"))  # a drive in ANY segment, not only the first
    ):
        raise VolumeError(sentence.said("unsafe member path in the volume manifest: {name!r}", name=name))


def _require_distinct_member_names(m: dict[str, Any]) -> None:
    """Two members that name one staged file ("a\\b" and "a/b", "./a" and "a") are refused: the second would overwrite what the first was
    checked as. Run AFTER ``_require_each_volume_read_once``, whose reason ("listed more than once") names a volume listed twice more exactly."""
    from src.backup.artifact import member_name

    seen: set[str] = set()
    for mm in m.get("members") or []:
        spelled = str(PurePosixPath(member_name(str(mm.get("name") or ""))))
        if spelled in seen:
            raise VolumeError(sentence.said(
                "two members of the volume manifest name the same file: {spelled!r}",
                spelled=spelled,
            ))
        seen.add(spelled)


def _require_safe_volume_name(name: str) -> None:
    """Volume file names must be plain basenames — never a path that could make
    verify/restore read or write outside the set directory."""
    from src.backup.windows_names import segment_unsafe_here

    # row 601: on Windows "report.pdf." or "NUL" passes the character class and names ANOTHER file (or a device): a parity
    # recovery's replace would land on a file of the folder that is not in the set
    if not name or name in {".", ".."} or not _SAFE_VOL_NAME.fullmatch(name) or segment_unsafe_here(name):
        raise VolumeError(sentence.said("unsafe volume file name in the volume manifest: {name!r}", name=name))


def _require_safe_file_category(category: str) -> None:
    """A file member's destination root is CHOSEN, never composed. An allowlist is the
    right shape here (unlike ``rel``, where any relative path is legitimate): the set of
    live directories a restore may write into is fixed and known, so anything else is a
    manifest describing a placement this build does not perform."""
    from src.backup.folder_backup import _CATEGORIES

    if category not in _CATEGORIES:
        raise VolumeError(sentence.said(
            "unknown file-member category in the volume manifest: {category!r}",
            category=category,
        ))


def _require_safe_manifest_names(m: dict[str, Any]) -> None:
    """Reject traversal/absolute names ANYWHERE a manifest names a file. A
    signature only proves internal consistency with the EMBEDDED key — anyone
    can self-sign — so verify, parity recovery and reassembly all guard names
    BEFORE touching the filesystem. This MUST cover every manifest field that
    becomes a path: the volume registry, parity volumes, member names AND their
    per-member volume references, plus the top-level ``corpus_member`` /
    ``wal_member`` (the restore corpus-fold path turns those into ``staging /
    <name>`` and unlinks them — an unguarded ``..`` escapes the staging dir into
    the data dir, i.e. an arbitrary-file delete of the live corpus).

    ``file_members`` adds TWO more path-bearing fields and they are the reason the
    2026-07-10 lesson is quoted above: the placement step composes ``targets[category] /
    rel`` into the LIVE data directory, so a field not called "name" becomes a path there.
    ``category`` is checked against a fixed allowlist rather than for traversal — it
    selects a destination root, so the only safe values are the ones we know, and an
    unknown one is refused rather than joined."""
    for v in m.get("volumes") or []:
        _require_safe_volume_name(str(v.get("name") or ""))
    for pv in (m.get("parity") or {}).get("volumes") or []:
        _require_safe_volume_name(str(pv.get("name") or ""))
    for mm in m.get("members") or []:
        _require_safe_member_name(str(mm.get("name") or ""))
        for vname in mm.get("volumes") or []:
            _require_safe_volume_name(str(vname or ""))
    if m.get("corpus_member") is not None:
        _require_safe_member_name(str(m.get("corpus_member")))
    if m.get("wal_member") is not None:
        _require_safe_member_name(str(m.get("wal_member")))
    for fm in m.get("file_members") or []:
        _require_safe_member_name(str(fm.get("name") or ""))
        _require_safe_member_name(str(fm.get("rel") or ""))
        _require_safe_file_category(str(fm.get("category") or ""))


def _vol_name(member: str, i: int, run_token: str) -> str:
    """Filesystem-safe volume name for (member, slice), unique PER RUN for newly
    emitted volumes. A refresh never overwrites a file the previous complete
    manifest references (reused volumes keep their recorded names; superseded
    ones are garbage-collected only AFTER the new manifest is finalized) — so an
    interrupted or cancelled refresh leaves the previous backup fully restorable."""
    tag = hashlib.sha256(member.encode("utf-8")).hexdigest()[:12]
    return f"vol-{tag}-{i:05d}-{run_token}.ooenc"


def _key_check(passphrase: str) -> str:
    return encrypt_bytes(_KEY_CHECK_PLAINTEXT, passphrase).hex()


def _key_check_ok(token: object, passphrase: str) -> bool:
    if not isinstance(token, str) or not token:  # row 308: a manifest of another shape proves nothing
        return False
    try:
        return decrypt_bytes(bytes.fromhex(token), passphrase) == _KEY_CHECK_PLAINTEXT
    except (EncryptionError, ValueError):
        return False


def _manifest_signature_state(m: dict[str, Any]) -> str:
    """verified | bad-signature | unsigned — over the manifest minus its signature."""
    sig = m.get("signature")
    if not isinstance(sig, dict) or not sig.get("signature") or not sig.get("public_key"):
        return "unsigned"
    if gives_a_field_twice(sig):  # row 1489: nothing signs the signature's own fields
        return "bad-signature"
    try:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

        from src.reporting.evidence import canonical_bytes

        body = {k: v for k, v in m.items() if k != "signature"}
        pub = Ed25519PublicKey.from_public_bytes(bytes.fromhex(sig["public_key"]))
        pub.verify(bytes.fromhex(sig["signature"]), canonical_bytes(body))
        return "verified"
    except Exception:  # noqa: BLE001 - any failure is exactly "bad-signature"
        return "bad-signature"


def _sign_manifest(m: dict[str, Any]) -> dict[str, str]:
    from src.reporting.evidence import (
        canonical_bytes,
        load_or_create_signing_key,
        public_key_hex,
    )

    key = load_or_create_signing_key()
    body = {k: v for k, v in m.items() if k != "signature"}
    return {
        "algorithm": "ed25519",
        "public_key": public_key_hex(key),
        "signature": key.sign(canonical_bytes(body)).hex(),
    }


# --------------------------------------------------------------------------- #
#  Corpus source (the live default + a seam for tests/benches)
# --------------------------------------------------------------------------- #
@dataclass
class SnapshotCopy:
    """A temporary copy of the corpus, made because the live file alone was not a complete
    image (a long reader kept committed frames only in the write-ahead log). It lives in the
    export's staging dir on the destination drive; the corpus member streams from it."""

    path: Path
    bytes: int  # the copy's size on disk
    seconds: float  # how long the copy took (collection stayed paused, writes were not gated)
    gate_held_s: float  # how long the write gate was held by the window that decided to copy


@dataclass
class CorpusSource:
    """What the corpus member streams from. ``freeze()`` yields the residual WAL
    path (or None) with the file guaranteed stable for the duration, OR a
    :class:`SnapshotCopy` when the live file alone was not a complete image and the
    corpus was copied inside the freeze (the member then streams from the copy).
    ``facts_key`` opens the store for the descriptive stats when the ambient process
    key is not its key (test/bench corpora); the live store always opens with the
    ambient key. ``logical_bytes`` is the live store's real size through the log
    (``page_count`` x ``page_size``), which the sizing and the free-space check use
    instead of the main file's size; ``snapshot`` is set when the copy was already made
    before the sizing."""

    path: Path
    member_name: str
    encrypted: bool
    freeze: Callable[[], Any]  # context manager -> Path | SnapshotCopy | None
    facts_key: str | None = None
    logical_bytes: int | None = None
    snapshot: SnapshotCopy | None = None
    #: The corpus volumes are re-emitted in full whatever the destination already holds (a copy
    #: re-encrypts an encrypted store with fresh IVs), so they earn no reuse credit in the check.
    rewrites_corpus: bool = False
    #: R873: how the live corpus's segment files are taken (:class:`_SegmentHold`); None for an injected source.
    segments: Any = None


@dataclass
class _SegmentHold:
    """R873: the corpus segment files of a live backup, taken at the same moment as the shared file.

    The rule is one order, as everywhere (``writer.connection_first``): the pooled connection the inventory reads the
    registry with is checked out FIRST, then the write gate is taken, then the segment files are frozen
    (``segment_open.frozen_files``: no segment write of this process runs or starts) inside it. The freeze is then held
    until the shared file's image is fixed: to the end of the gate window when the live file streams (the inventory is
    taken and the files streamed inside it), or across the copy when the shared file is copied (a reader held the log,
    a late copy, or newsletters are filtered). In a copy, the segments are copied too, under the same freeze, and the
    copies stream later (``inventory`` is then set and ``taken`` True). The pending source deletions are read after the
    shared copy, still frozen, so a delete that began meanwhile is listed (a delete records its intent in the shared file
    first, then its segment step waits on the freeze, and the source's shared rows go last).

    Known cost, stated: a segment writer takes the write gate before it waits on the freeze, so while the segments are
    frozen outside the gate (across a copy) a source delete or a segment write started then holds the gate until the
    copies end, and other writes queue behind it. Collection is paused for the copy; the freeze never outlasts it."""

    session: Any = None
    inventory: Any = None
    taken: bool = False
    copied_bytes: int = 0
    #: Row 576: the freeze gave up (a segment write ran past its wait), so no segment file is a fixed image: each is
    #: listed "not backed up" (``not_frozen``) and none rides.
    not_frozen: bool = False


@contextmanager
def _registry_session() -> Iterator[Any]:
    """A session whose pooled connection is checked out now, before any write gate (connection first); None when none
    could be had (the inventory then says the segment list could not be read)."""
    from src.database.session import SessionLocal
    from src.database.writer import connection_first

    s = None
    try:
        s = SessionLocal()
        try:
            connection_first(s)
        except Exception as exc:  # noqa: BLE001 - said as "could not be read" in the backup, never as "no segments"
            log_failure(_LOG, "backup: no database connection for the corpus segment list", exc, level=logging.WARNING)
            yield None
            return
        yield s
    finally:
        if s is not None:
            s.close()


def _freeze_segments(hold: _SegmentHold | None, stack: ExitStack) -> None:
    """Check the registry session out, take the write gate, freeze the segment files inside it and release the gate:
    the freeze (and the session) stay on ``stack``, which the caller's ``with`` closes. Nothing when ``hold`` is None.
    A plain function and not a context manager, so everything it takes is on the caller's already-entered stack."""
    if hold is not None and not _segment_writes_on():
        # Segment writing is switched off in this build: no segment file can change or appear while the copy runs, so
        # no freeze (and no second gate) is needed; the files are still listed and copied, through a session of their own.
        from src.backup import segment_members

        hold.session = segment_members.OWN_SESSION
        hold = None
    if hold is not None:
        from src.database import segment_open
        from src.database.writer import write_lock

        hold.session = stack.enter_context(_registry_session())
        with write_lock():
            try:
                stack.enter_context(segment_open.frozen_files())
            except segment_open.FreezeTimedOut:
                hold.not_frozen = True


def _wait_for_parts_start() -> None:
    """Row 1084 (reader C, #2700): a backup right after unlock waits, before any gate or freeze, for the start that opens
    the library's parts (its sweeps may rename part files); refused, nothing written, when it has not ended in time. Waiting
    later, under the freeze, would hold writes the start may need and count its parts as not open."""
    from src.database import segment_open

    if not segment_open.wait_started(segment_open.FILE_WORK_START_WAIT_S):
        raise VolumeError("the library parts are still being opened; try the backup again in a moment")


def _segment_writes_on() -> bool:
    """Whether this build writes segment files (the one switch stays in ``segment_open``; read through its guard)."""
    from src.database import segment_open

    try:
        segment_open.require_writes()
    except segment_open.SegmentError:
        return False
    return True


def _copy_segments(hold: _SegmentHold | None, tmp_dir: Path, include_newsletters: bool, hooks: _LiveHooks) -> None:
    """Under the freeze :func:`_freeze_segments` holds: list the segment files and copy them into the backup's private
    temporary folder, then read the pending deletions (after the shared copy, see :class:`_SegmentHold`)."""
    if hold is None:
        return
    from src.backup import segment_members

    if hold.not_frozen:
        hold.inventory = segment_members.unfrozen_inventory(hold.session)
        hold.taken = True
        return
    inv = segment_members.take_inventory(include_newsletters=include_newsletters, session=hold.session)
    if inv is not None and inv.files:
        try:
            hold.copied_bytes = segment_members.copy_files(inv, tmp_dir / "corpus-segments", hooks.should_stop)
        except segment_members.CopyStopped:
            hooks.on_stopped()
            raise VolumeStopped("volume backup stopped") from None
    if inv is not None:
        inv.pending_deletes = segment_members.open_intents(hold.session)
    hold.inventory = inv
    hold.taken = True


def _segment_space(segment_bytes: int, copies: bool) -> dict[str, Any]:
    """The segment part of a copy's space check, empty when there are no segment files."""
    return {"segment_bytes": segment_bytes, "segment_copies": copies} if segment_bytes else {}


def _noop(*_a: Any, **_k: Any) -> None:
    return None


def _no_credit(_member: str) -> int:
    return 0


@dataclass
class _LiveHooks:
    """What the live source needs from the export that built it, so a copy can be sized,
    refused for, labelled, journalled and cancelled from inside the freeze. The defaults
    make ``_live_corpus_source`` callable on its own (tests, benches)."""

    side_bytes: int = 0
    #: R873: the live corpus's segment files (estimated), apart from ``side_bytes``: they are written AFTER the corpus
    #: member, so a late copy's check asks for them still, and a copy path also copies them (they count twice there).
    segment_bytes: int = 0
    parity_fraction: float = 0.1
    should_stop: Callable[[], bool] | None = None
    set_phase: Callable[[str], None] = _noop
    milestone: Callable[..., None] = _noop
    on_stopped: Callable[[], None] = _noop
    #: bytes of the destination's existing volumes that this run can still reuse, for every member
    #: EXCEPT the named corpus member (its volumes are rewritten after a copy, so they earn no credit)
    reuse_credit: Callable[[str], int] = _no_credit


@contextmanager
def _no_freeze() -> Iterator[None]:
    yield None


_CKPT_SQL = {
    "PASSIVE": "PRAGMA wal_checkpoint(PASSIVE)",
    "TRUNCATE": "PRAGMA wal_checkpoint(TRUNCATE)",
}


def _scrub_log(conn: Any) -> None:
    """Row 1579: overwrite the log's old copies of the store's first page before this checkpoint gives their blocks back. Not while
    another thread is writing (it would have to wait for it): that log is emptied as it is. Never raises."""
    from src.database.log_scrub import STORE_FILE, scrub_before_emptying
    from src.database.writer import WriteGateBusy, write_lock

    try:
        with write_lock(timeout=0.05):
            scrub_before_emptying(conn.connection.driver_connection, conn.connection.info.get(STORE_FILE))
    except WriteGateBusy:
        _LOG.debug("backup: the log is emptied without cleaning it first, another write is running")


def _wal_row(mode: str) -> tuple[int, int, int] | None:
    """The result row ``(busy, log frames, checkpointed frames)`` of ``PRAGMA wal_checkpoint``
    in ``mode`` (``PASSIVE`` never waits for a reader or a writer; ``TRUNCATE`` waits for readers
    up to the connection's busy timeout), run through a pooled connection. ``None`` when the
    call raised or answered something unreadable: UNKNOWN, never "complete"."""
    from src.database.session import engine

    try:
        with engine.connect() as conn:
            if mode == "TRUNCATE":
                _scrub_log(conn)
            row = conn.exec_driver_sql(_CKPT_SQL[mode]).fetchone()
        if row is None or len(row) < 3:
            return None
        return int(row[0]), int(row[1]), int(row[2])
    except Exception as exc:  # noqa: BLE001 - checkpoint is best-effort; the caller treats None as unknown
        log_failure(_LOG, f"backup: WAL checkpoint ({mode}) failed", exc, level=logging.WARNING)
        return None


def _wal_complete(db_path: Path, row: tuple[int, int, int] | None) -> bool | None:
    """Whether the MAIN FILE ALONE is a complete image of the committed state: ``True``, ``False``
    (frames remain only in the log) or ``None`` (cannot tell).

    The decision is the checkpoint's own row, not the size of the ``-wal`` file: a reader that
    started after the last commit leaves ``(0, 104, 104)`` from a PASSIVE probe (``(1, 104, 104)``
    from a TRUNCATE) and a 428 KB ``-wal`` whose frames are ALL in the main file (a main-file-only
    copy had every row), while a reader older than a later commit leaves ``(0, 206, 104)`` (PASSIVE;
    ``busy`` is 1 for a TRUNCATE) and an unusable main file. A negative log count is a store
    that is not in WAL mode ONLY WHEN ``busy`` is 0: ``(1, -1, -1)`` is what SQLite answers when
    ANOTHER connection holds the checkpoint lock (measured: a TRUNCATE busy-waiting on an old
    reader makes a PASSIVE probe and a second TRUNCATE both read it, while a main-file-only copy
    lacked its tables), so it is UNKNOWN, and unknown copies. With no row (the call raised) only an
    EMPTY or missing ``-wal`` is proof of completeness."""
    if row is not None:
        busy, log, checkpointed = row
        if log < 0:
            return None if busy else True
        return checkpointed >= log
    wal = db_path.with_name(db_path.name + "-wal")
    try:
        return True if (not wal.exists() or wal.stat().st_size == 0) else None
    except OSError:
        return None


def _drain_wal(db_path: Path) -> Path | None:
    """Fold the WAL into the main file, and say whether the main file ALONE is now a complete
    image. Returns ``None`` when it is, else the ``-wal`` path (frames remain only in the log:
    a reader older than a later commit holds them, or the checkpoint could not run and the log is
    not empty). The caller never carries that WAL: it copies the corpus through a read
    transaction instead.

    A free PASSIVE step first: when it already shows every frame in the main file, nothing is
    gained by waiting for the log to reset (a backup does not need the file reset), so a reader
    that holds only the END of the log no longer costs the 30 s hold. Otherwise TRUNCATE, which
    waits for readers up to the pooled connection's busy timeout (one wait, not sixty retries),
    re-read after each try until ``_CHECKPOINT_WAIT_S``; a call that raised ends the retrying."""
    wal = db_path.with_name(db_path.name + "-wal")
    started = time.monotonic()
    passive = _wal_row("PASSIVE")
    if _wal_complete(db_path, passive):
        _journal_drain(passive, None, 0, started)
        return None
    deadline = time.monotonic() + _CHECKPOINT_WAIT_S
    tries = 0
    while True:
        row = _wal_row("TRUNCATE")
        tries += 1
        if _wal_complete(db_path, row):
            _journal_drain(passive, row, tries, started)
            return None
        if row is None or time.monotonic() >= deadline:
            _LOG.info(
                "backup: the main file is not a complete image (checkpoint row %s)", row
            )
            _journal_drain(passive, row, tries, started, failed=row is None)
            return wal
        time.sleep(0.5)


def _journal_drain(passive: Any, truncate: Any, tries: int, started: float, *, failed: bool = False) -> None:
    """Keep the backup's checkpoint in the storage-events journal as ONE event (the PASSIVE row, the last TRUNCATE row, how many
    TRUNCATE tries and the seconds), not one per retry: a backup that waits for a reader would otherwise fill the journal's ten places
    by itself. Never raises."""
    storage_events.note_checkpoint(
        "backup",
        passive=passive,
        truncate=truncate,
        seconds=time.monotonic() - started,
        outcome="failed" if failed else "done",  # ``failed``: the TRUNCATE itself raised (``_wal_row`` swallowed it and answered None)
        error="the TRUNCATE gave no row" if failed else None,
        extra={"truncate_tries": tries},
    )


def _logical_db_bytes(path: Path) -> int:
    """The store's size through the log: ``PRAGMA page_count`` x ``page_size``, never less than
    the main file. A log that holds growth leaves the main file short (measured: main file 8,192
    bytes, logical size 8,220,672), so sizing or refusing from ``stat()`` under-counts exactly the
    case a copy exists for."""
    try:
        size = path.stat().st_size
    except OSError:
        size = 0
    try:
        from src.database.session import engine

        with engine.connect() as conn:
            pages = int(conn.exec_driver_sql("PRAGMA page_count").scalar() or 0)
            page_size = int(conn.exec_driver_sql("PRAGMA page_size").scalar() or 0)
        return max(size, pages * page_size)
    except Exception:  # noqa: BLE001 - fall back to the file size, as before
        return size


@contextmanager
def _collection_paused(notes: list[str]) -> Iterator[None]:
    """Pause background collection while the corpus is copied, and resume it after.

    The copy holds the single-writer gate for its whole duration, which on a
    multi-gigabyte corpus going to an external drive is a long time. Every collector
    worker that reaches its next write meanwhile queues on that gate from inside
    ``before_flush``, on a session that ALREADY holds a pooled connection -- so on the
    small tier (6 + 6) the workers plus the indexer filled the pool, and the task
    manager's own poll (``GET /api/scheduler/activity``) waited out the 30 s pool
    timeout and returned 500 for the rest of the copy (field terminal extract,
    2026-09-29, v0.4.0). Restore already pauses collection for the same reason; the
    export never did.

    Paused BEFORE the gate is taken, so a pass winds down through its normal writes
    rather than piling up behind the copy. :func:`exclusive_window` is re-entrant and
    restores what it found, so an export nested in an outer window (a release run, a
    diagnostics bundle) never resumes collection early. Best-effort, like restore's:
    a pause that fails is noted and the export continues, because the gate -- not
    this pause -- is what keeps the snapshot consistent."""
    with ExitStack() as stack:
        try:
            from src.scheduler.runner import exclusive_window

            was_paused = stack.enter_context(exclusive_window())
        except Exception as exc:  # noqa: BLE001 - the pause is a courtesy, never load-bearing
            log_failure(_LOG, "backup: pausing background collection failed", exc, level=logging.WARNING)
            notes.append(
                "background collection could not be paused for the corpus copy; the "
                "copy is still consistent (the write gate holds), but the app may be "
                "slow to answer until it finishes"
            )
        else:
            if was_paused:
                notes.append(
                    "background collection was paused while the corpus was copied, "
                    "and resumed afterwards"
                )
        yield


_SNAPSHOT_NOTE = "a temporary copy of your data was made so this backup is complete"
_GATE_OFF_NOTE = (
    "WARNING: OO_WRITE_GATE=0 — the write gate was disabled, so the "
    "corpus was NOT streamed under a write pause. If collection was "
    "active this snapshot may be inconsistent; re-enable the gate (or "
    "stop collection) for a guaranteed-consistent backup."
)


def _snapshot_file(live: Path, dest: Path, should_stop: Callable[[], bool] | None) -> None:
    """One read-transaction copy of the live corpus (the backup API for a plaintext store,
    ``sqlcipher_export`` for an encrypted one, KEYED with the live key: no plaintext lands on
    disk). ``should_stop`` is passed only when there is one, so a spy of the two-argument call
    keeps working."""
    from src.database import connect as _connect

    if should_stop is None:
        _connect.snapshot_preserving(live, dest)
    else:
        _connect.snapshot_preserving(live, dest, should_stop=should_stop)


def _take_snapshot(
    live: Path,
    tmp_dir: Path,
    member: str,
    hooks: _LiveHooks,
    *,
    gate_held_s: float,
    side_written: bool = False,
    segment_copies: bool = False,
) -> SnapshotCopy:
    """Copy the live corpus into ``tmp_dir`` (on the DESTINATION drive), after refusing for lack
    of room BEFORE a byte is written. Runs under the collection pause the caller already holds
    and with NO write gate: the copy is one read transaction, so it is a consistent image
    whatever commits meanwhile, and holding the gate for it would stall every writer for minutes
    (the incident tests/test_export_pauses_collection.py records). A stop interrupts an encrypted
    copy within about a second; a plaintext copy (the backup API) cannot be interrupted and the
    stop takes effect when it ends. ``side_written`` is True for a LATE copy, taken after the side
    members and blobs were written (or reused) at the destination: their bytes are already on disk,
    so the check must not ask for them a second time."""
    copy_bytes = _logical_db_bytes(live)
    _preflight_snapshot(
        tmp_dir.parent,
        copy_bytes,
        hooks.side_bytes,
        hooks.parity_fraction,
        side_written=side_written,
        credit=hooks.reuse_credit(member),
        # R873: only when there are segment files, so the check of a corpus without them is the call it always was
        **_segment_space(hooks.segment_bytes, segment_copies),
    )
    remember_snapshot_destination(tmp_dir.parent)
    hooks.set_phase("snapshot")
    hooks.milestone("stage_begin", "export:snapshot", copy_bytes=copy_bytes)
    snap = tmp_dir / member
    t0 = time.monotonic()
    from src.database.connect import SnapshotStopped

    try:
        _snapshot_file(live, snap, hooks.should_stop)
    except SnapshotStopped:
        hooks.on_stopped()
        raise VolumeStopped("volume backup stopped") from None
    seconds = time.monotonic() - t0
    size = snap.stat().st_size
    hooks.milestone("stage_end", "export:snapshot", seconds=round(seconds, 3), bytes=size)
    return SnapshotCopy(path=snap, bytes=size, seconds=seconds, gate_held_s=gate_held_s)


def _clean_source(
    live: Path,
    tmp_dir: Path,
    member: str,
    enc: bool,
    notes: list[str],
    hooks: _LiveHooks,
    logical_bytes: int,
    segments: _SegmentHold | None = None,
) -> CorpusSource:
    """The live file, streamed under the pause and the gate once the drain says the main file
    alone is a complete image: today's sequence. If the drain finds frames only in the log (a
    reader appeared after the probe: the gap holds the side members and the blobs and can last
    hours) the corpus is copied HERE, late, under the same pause window, instead of failing the
    export or carrying the log."""

    @contextmanager
    def freeze() -> Iterator[Path | SnapshotCopy | None]:
        from src.database.writer import gate_enabled, write_lock

        with _collection_paused(notes), ExitStack() as held, ExitStack() as gate:
            if segments is not None:
                # R873: the connection first, then the gate, then the segment freeze inside it, held to the end of the
                # window (the inventory and the segment members are taken inside it, after the corpus member); on a
                # late copy, held across the copy and the segments' own copies, then released before anything streams
                # (see _SegmentHold).
                segments.session = held.enter_context(_registry_session())
            gate_t0 = time.monotonic()
            gate.enter_context(write_lock())
            if segments is not None:
                from src.database import segment_open

                try:
                    held.enter_context(segment_open.frozen_files())
                except segment_open.FreezeTimedOut:
                    segments.not_frozen = True  # row 576: the segments are listed "not backed up", none rides
            if _drain_wal(live) is None:
                if not gate_enabled():
                    # The write gate IS the snapshot-consistency guarantee: collection
                    # writes pause while the corpus streams. Under OO_WRITE_GATE=0 the
                    # lock is a no-op, so a concurrent commit could tear the streamed
                    # image while the summary still reports a "writes paused" phase.
                    # Degrade LOUDLY — never present a possibly-inconsistent backup as
                    # a paused-and-consistent one.
                    notes.append(_GATE_OFF_NOTE)
                yield None
                return
            gate_s = time.monotonic() - gate_t0
            gate.close()  # collection stays paused; the copy is a read transaction
            copy = _take_snapshot(
                live, tmp_dir, member, hooks, gate_held_s=gate_s, side_written=True,
                segment_copies=segments is not None,
            )
            if segments is not None:
                # The segments are copied under the same freeze, which then ends: a segment writer that took the gate
                # waits on the freeze, so the freeze must not outlast the copies (the corpus streams for hours).
                _copy_segments(segments, tmp_dir, True, hooks)
                segments.session = None
                held.close()
            notes.append(_SNAPSHOT_NOTE)
            yield copy

    return CorpusSource(
        path=live, member_name=member, encrypted=enc, freeze=freeze, logical_bytes=logical_bytes, segments=segments
    )


def _live_corpus_source(
    tmp_dir: Path,
    include_newsletters: bool,
    notes: list[str],
    hooks: _LiveHooks | None = None,
) -> CorpusSource:
    from src.backup.sqlite_backup import live_db_path
    from src.database.connect import is_encrypted_file

    hooks = hooks or _LiveHooks()
    live = live_db_path()
    enc = bool(is_encrypted_file(live))
    member = "corpus.db.sqlcipher" if enc else "corpus.db"
    if include_newsletters:
        logical = _logical_db_bytes(live)
        clean = _clean_source(live, tmp_dir, member, enc, notes, hooks, logical, _SegmentHold())
        # THE PROBE: one PASSIVE row, no pause and no gate (PASSIVE waits for nobody). A main
        # file that is already a complete image takes today's sequence, unchanged.
        if _wal_complete(live, _wal_row("PASSIVE")):
            return clean
        # A reader older than a commit (or an unreadable row): the EARLY WINDOW decides BEFORE the
        # sizing, so the volume sizing, the free-space check and the facts all see the copy. One
        # pause window covers the drain and the copy; the notes it writes are kept only if a
        # copy was made (a reader that left costs nothing and leaves no false sentence behind).
        from src.database.writer import write_lock

        early_notes: list[str] = []
        copy: SnapshotCopy | None = None
        early_segments = _SegmentHold()
        with _collection_paused(early_notes):
            gate_t0 = time.monotonic()
            with write_lock():
                residual = _drain_wal(live)
            gate_s = time.monotonic() - gate_t0
            if residual is not None:
                # R873: the segment files are frozen (inside the gate) before the copy begins and stay frozen until
                # they are copied after it, so the copy and the segments are one moment of the corpus.
                with ExitStack() as frozen:
                    _freeze_segments(early_segments, frozen)
                    copy = _take_snapshot(live, tmp_dir, member, hooks, gate_held_s=gate_s, segment_copies=True)
                    _copy_segments(early_segments, tmp_dir, True, hooks)
                    early_segments.session = None
        if copy is None:
            return clean
        notes.extend(early_notes)
        notes.append(_SNAPSHOT_NOTE)
        return CorpusSource(
            path=copy.path,
            member_name=member,
            encrypted=enc,
            freeze=_no_freeze,
            snapshot=copy,
            rewrites_corpus=True,
            segments=early_segments,
        )

    # Newsletter exclusion needs a modifiable copy: a DISPOSABLE snapshot that
    # PRESERVES the at-rest encryption state (never a plaintext staging), filtered
    # in place, streamed instead of the live file. An encrypted copy is re-encrypted with fresh
    # IVs, so its corpus volumes are never reused; a plaintext one still is (the filtered copy of
    # an unchanged corpus hashes the same), so only the encrypted case withholds the credit.
    from src.database.connect import snapshot_preserving

    # Refused for lack of room BEFORE a byte is copied, like the other copy paths.
    # An encrypted copy is filtered and rewritten in place (``newsletter_export``): its rollback
    # journal holds at most the file again, the merged search index is added, and then the fresh file
    # is written, all before the volumes exist. The extra is the copy plus its index, and the index is
    # part of the copy, so it is at most two copies; the filter asks again, exactly, on the copy.
    _preflight_snapshot(
        tmp_dir.parent,
        _logical_db_bytes(live),
        hooks.side_bytes,
        hooks.parity_fraction,
        credit=hooks.reuse_credit(member),
        transient_bytes=2 * _logical_db_bytes(live) if enc else 0,
        **_segment_space(hooks.segment_bytes, True),
    )
    snap = tmp_dir / member
    # The copy is one read transaction (``snapshot_preserving`` without ``allow_file_copy``
    # takes NO write gate), so it gets the collection pause only. The filtering below works
    # on the private copy.
    remember_snapshot_destination(tmp_dir.parent)  # a crash's leftover is swept at the next boot
    nl_segments = _SegmentHold()
    with _collection_paused(notes), ExitStack() as frozen:
        _freeze_segments(nl_segments, frozen)
        snapshot_preserving(live, snap)
        # R873: copied under the freeze taken before the copy began (see _SegmentHold); a segment holding a
        # newsletter article cannot be filtered as a file and is listed "not backed up".
        _copy_segments(nl_segments, tmp_dir, False, hooks)
        nl_segments.session = None
    _drop_newsletters_in_file(snap, notes)
    notes.append(
        "newsletters excluded: the corpus was copied and filtered"
        + (" (an encrypted corpus is re-encrypted by the copy, so its volumes are rewritten)" if enc else "")
    )
    return CorpusSource(
        path=snap, member_name=member, encrypted=enc, freeze=_no_freeze, rewrites_corpus=enc, segments=nl_segments
    )


def _drop_newsletters_in_file(db_path: Path, notes: list[str] | None = None) -> int:
    """Drop imported-newsletter articles from a DISPOSABLE snapshot, plaintext or
    SQLCipher (opened through the one factory with the ambient key). An encrypted copy is not
    vacuumed (VACUUM builds its new copy in memory under SQLCipher): it is rewritten into a fresh
    file instead, see ``src/backup/newsletter_export.py``, which says in ``notes`` which path ran."""
    from src.backup.artifact import _drop_newsletter_rows
    from src.database.connect import connect, is_encrypted_file

    if is_encrypted_file(db_path):
        from src.backup.newsletter_export import drop_newsletters_encrypted

        return drop_newsletters_encrypted(db_path, notes)
    con = connect(db_path, check_same_thread=False)
    try:
        return _drop_newsletter_rows(con)
    finally:
        con.close()


def _corpus_facts(path: Path, key: str | None = None) -> tuple[dict[str, Any], str | None]:
    """Table counts + a streamed article commitment + the alembic revision, read
    through the ONE connection factory (plaintext or SQLCipher with the ambient
    key). Bounded memory: the commitment is a running hash chain, never a list.

    Degrades honestly: an unreadable store (e.g. a bench file that is not an OO
    corpus) yields empty counts and a null commitment rather than failing the
    backup — the member checksums still protect the bytes themselves."""
    from src.database.connect import connect

    counts: dict[str, int] = {}
    commitment: dict[str, Any] | None = None
    rev: str | None = None
    try:
        conn = connect(path, key=key, check_same_thread=False)
    except Exception as exc:  # noqa: BLE001 - stats are descriptive; bytes are still protected
        log_failure(_LOG, "backup: could not open the corpus for stats", exc, key, level=logging.WARNING)
        return {"tables": counts, "articles_commitment": None}, None
    try:
        cur = conn.cursor()
        try:
            tables = [
                r[0]
                for r in cur.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' "
                    "AND name NOT LIKE 'sqlite_%' AND name NOT LIKE 'article_fts%'"
                ).fetchall()
            ]
            for t in tables:
                # the guard-clause form: a loop whose body ends in a bare ``if`` has its back-edge outside the exception table of the ``try``
                # around it on CPython 3.13, so an interrupt delivered there would skip the ``finally`` that closes the connection (R163)
                if not _SAFE_ID.match(t):
                    continue
                cur.execute(f'SELECT COUNT(*) FROM "{t}"')  # noqa: S608  # nosec B608 # identifier from sqlite_master, validated against _SAFE_ID; no user input
                counts[t] = int(cur.fetchone()[0])
            if "articles" in counts:
                from src.reporting.evidence import canonical_bytes

                h = hashlib.sha256()
                n_rows = 0
                # hash order rides the unique hash index (index-only scan) — an
                # id-ordered scan would drag whole article rows (content included)
                # through the SQLCipher codec (the measured column-order trap).
                cur.execute("SELECT id, hash FROM articles ORDER BY hash")
                while True:
                    rows = cur.fetchmany(10_000)
                    if not rows:
                        break
                    for rid, ahash in rows:
                        h.update(
                            hashlib.sha256(canonical_bytes({"id": rid, "hash": ahash})).digest()
                        )
                        n_rows += 1
                commitment = {
                    "method": _COMMITMENT_METHOD,
                    "value": h.hexdigest(),
                    "n": n_rows,
                }
            try:
                cur.execute("SELECT version_num FROM alembic_version")
                row = cur.fetchone()
                rev = row[0] if row else None
            except Exception:  # noqa: BLE001 - unstamped file: honest None
                rev = None
        finally:
            cur.close()
    except Exception as exc:  # noqa: BLE001 - stats stay descriptive, never fail the backup
        log_failure(_LOG, "backup: corpus stats failed", exc, key, level=logging.WARNING)
    finally:
        conn.close()
    return {"tables": counts, "articles_commitment": commitment}, rev


def _seg_prefix() -> str:
    from src.backup.segment_members import MEMBER_PREFIX

    return MEMBER_PREFIX


def _emit_segment_members(
    st: _EmitState,
    members_out: list[dict[str, Any]],
    include_newsletters: bool,
    ms: Callable[..., None],
    hold: _SegmentHold | None = None,
) -> Any:
    """R873: stream the corpus's segment files. When they were copied with the shared file (``hold.taken``) the copies
    stream; otherwise, inside the corpus window and the freeze the window already holds (taken again here, which nests),
    they are listed and streamed as they are on disk, through the session checked out before the gate. Returns the
    inventory, or None when the corpus has no segment file (the backup is then exactly as before)."""
    from src.backup import segment_members
    from src.database import segment_open

    with ExitStack() as frozen:
        session = hold.session if hold is not None else segment_members.OWN_SESSION
        if hold is not None and hold.taken:
            inv = hold.inventory
        elif hold is not None and hold.not_frozen:
            inv = segment_members.unfrozen_inventory(session)
        else:
            try:
                frozen.enter_context(segment_open.frozen_files())
            except segment_open.FreezeTimedOut:
                inv = segment_members.unfrozen_inventory(session)
            else:
                inv = segment_members.take_inventory(include_newsletters=include_newsletters, session=session)
        if inv is None:
            return None
        ms("stage_begin", "export:segment_members", durable=False, n=len(inv.files))
        for f in inv.files:
            e = _emit_member(st, MemberFile(f.entry["member"], segment_members.ROLE, f.path))
            e["sqlcipher"] = bool(f.entry["encrypted"])
            members_out.append(e)
        ms("stage_end", "export:segment_members", durable=False)
    return inv


# --------------------------------------------------------------------------- #
#  Members
# --------------------------------------------------------------------------- #
@dataclass
class MemberFile:
    name: str  # artifact member name (zip-member-style relative path)
    role: str
    path: Path  # stable source file on disk
    within: OneFolder | None = None  # the folder the file must lie in when it is opened (``folder_backup._open_within``)
    size: int | None = None  # as listed, for a file with ``within``: it is not looked at by its name again


#: Member-name prefix for the optional large public blobs. A namespace of its own so a
#: blob can never collide with a side member's name, and so the restore's placement step
#: can be keyed on the manifest rather than on a name convention.
_BLOB_PREFIX = "blobs"


def collect_blob_members(categories: Iterable[str], *, left_out: list[dict[str, Any]] | None = None) -> list[tuple[MemberFile, dict[str, Any]]]:
    """The wiki dumps / OSM extracts / model weights, as artifact members.

    S6.2, the top parked item of the 2026-07-12 closeout: one portable artifact should be
    able to carry these, so that a restore of a machine needs one thing rather than an
    encrypted artifact PLUS a folder copy whose association with it is the operator's
    memory.

    Enumeration is ``folder_backup.collect_items`` unchanged, which is what makes the
    skip-non-``done`` rule true here by construction rather than by a second
    implementation: it reads each download manager's OWN done state, so a partial file is
    never a member, and the model stores are deduped by content-addressed name.

    OPT-IN, and the reason is a ruling rather than caution. The 2026-06-21 large-data
    design copies these AS-IS, never encrypted, because that is what makes a 100 GB backup
    feasible and what keeps the in-app path at plain-folder-copy parity. Putting them in
    the volume artifact encrypts and parity-codes public, re-downloadable bytes -- which
    buys one artifact and costs the whole point of that ruling. Both are legitimate and
    they are not the same trade, so the caller chooses and the default is the behaviour
    that shipped: no categories, byte-identical output.

    Returns each member WITH its placement entry rather than leaving the caller to derive
    one from the member name: the name is built here from the pair, so splitting it back
    apart later would be re-deriving a fact this function already holds, and the two could
    drift the day the naming changes.

    THE SOURCES ARE LIVE FILES, not staged copies -- unlike every other member. In
    practice they are immutable (a completed download is never rewritten; model blobs are
    content-addressed), so the stability :func:`_emit_member` requires holds. A file
    DELETED mid-backup (an operator removing a model) fails the run loudly rather than
    writing an artifact whose index names bytes it does not carry, which is the direction
    to fail in: the run is repeatable, a quietly incomplete artifact is not. A Hugging Face
    file that is not taken goes to ``left_out``, and so into the manifest and the summary.
    """
    from src.backup.folder_backup import _CATEGORIES, collect_items

    cats = [c for c in categories if c in _CATEGORIES]
    if not cats:
        return []
    items = collect_items(
        include_wiki="wiki_dumps" in cats,
        include_osm="osm_regions" in cats,
        include_models="models" in cats,
        include_hf="hf_models" in cats,
        left_out=left_out,
    )
    out: list[tuple[MemberFile, dict[str, Any]]] = []
    for it in items:
        name = f"{_BLOB_PREFIX}/{it.category}/{it.rel}"
        out.append(
            (
                MemberFile(name, "blob", it.src, within=it.within, size=it.size if it.within else None),
                {"name": name, "category": it.category, "rel": it.rel},
            )
        )
    return out


def collect_lane_members(tmp_dir: Path) -> list[tuple[MemberFile, dict[str, Any]]]:
    """The living-source stores this build can merge back, snapshotted into ``tmp_dir`` (R729).

    Only ``lane_merge.MERGEABLE_KINDS``: a backup never carries a store its own build could
    not put back. An absent lane is skipped (absent is not empty). A snapshot that fails --
    a locked store, a full disk -- fails the run loudly rather than writing a backup that
    silently lacks what the operator ticked.
    """
    from src.backup.lane_merge import MERGEABLE_KINDS, snapshot_lane_for_backup
    from src.versioned.store import lane_exists

    out: list[tuple[MemberFile, dict[str, Any]]] = []
    for kind in MERGEABLE_KINDS:
        if not lane_exists(kind):
            continue
        snap = tmp_dir / "lanes" / f"{kind}.db"
        entry = snapshot_lane_for_backup(kind, snap)
        out.append((MemberFile(entry["name"], "lane", snap), entry))
    return out


@dataclass(frozen=True)
class _PrivateFolder:
    """A private staging folder and which folder it was when it was made, so that a clean-up never works in another one put in its place."""

    path: Path
    ident: tuple[int, int]

    def drop(self, copy: Path) -> None:
        """Empty one staged copy once it is written into the volumes, so that it need not take room for the hours the library may take. A
        small one (a key among them) is overwritten first, because its freed blocks could be read from a switched-off computer; an SSD or
        a copy-on-write file system can keep them anyway.

        Only through a handle on the file, which is not a link and has no second name, and only while the folder is still the one that was
        made: a name swapped for a link reaches nothing. Best effort: a copy that cannot be emptied never costs the export. The empty
        file goes with the folder."""
        if self.path not in copy.parents:
            return
        with suppress(OSError):
            fd = os.open(copy, os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0))
            try:
                st = os.fstat(fd)
                if stat.S_ISREG(st.st_mode) and st.st_nlink == 1 and self._is_still_there() and os.path.samestat(st, os.lstat(copy)):
                    if st.st_size <= 1024 * 1024:
                        os.write(fd, b"\0" * st.st_size)
                        os.fsync(fd)
                    os.ftruncate(fd, 0)
            finally:
                os.close(fd)

    def remove(self) -> None:
        """Remove the folder, emptying first what a stopped export still held. The owner marker goes last, with the folder."""
        if not self._is_still_there():
            _LOG.warning("backup: the private staging folder is not the one that was made; nothing was removed")
            return
        for p in self.path.rglob("*"):
            if p.name != _OWNER_MARKER:
                self.drop(p)
        _remove_staging_tree(self.path)

    def _is_still_there(self) -> bool:
        st = _real_folder(self.path)
        return st is not None and (st.st_dev, st.st_ino) == self.ident


@contextmanager
def _private_staging() -> Iterator[_PrivateFolder]:
    """The folder an export stages its small private members in: the signing keys, the annotations, the settings, the logs, the custody
    log and the inner manifest. In the DATA folder, which holds them in the same form already, never on the destination, where a killed
    export left them in clear and even a finished one had written them (row 1331). Removed when the export ends, whatever way; a kill's
    leftover goes at the next start (its marker names a dead process), and the panic wipe covers its name."""
    folder: _PrivateFolder | None = None
    try:
        path = make_restore_staging(data_dir(), ".bak-build-")
        made = os.lstat(path)
        folder = _PrivateFolder(path, (made.st_dev, made.st_ino))
        with active_staging(path):
            write_owner_marker(path)
            yield folder
    finally:
        if folder is not None:
            folder.remove()


@contextmanager
def _drive_staging(dest: Path) -> Iterator[Path]:
    """The folder on the DESTINATION for what is too large for the data folder's drive: the copies of the library and of the
    living-source stores, each keeping the encryption of the store it is made from. The destination is remembered before the folder is
    made, whatever will be put in it, so the next start sweeps a kill's leftover (row 1331)."""
    folder: Path | None = None
    try:
        remember_snapshot_destination(dest)
        folder = dest / f".bak-build-{secrets.token_hex(6)}"
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        remember_snapshot_destination(dest)  # again: a sweep that looked in between found the drive empty and dropped it
        with active_staging(folder):
            write_owner_marker(folder)  # a crash's leftover is told from a live job's dir by its owner
            yield folder
    finally:
        if folder is not None:
            shutil.rmtree(folder, ignore_errors=True)


def _staging_room(folder: Path, size: int) -> None:
    """Refuse before anything is copied when the disk of the DATA folder lacks the room for ``size`` bytes of private copies, with some to
    spare for the running app. The backup drive is not the one that is short, so the sentence says which disk is."""
    from src.backup.artifact import BackupSpaceError
    from src.backup.folder_backup import free_bytes, human_bytes
    from src.database.shut_out import wait_for_space

    needed, free = size + min(size, 64 * 1024 * 1024), free_bytes(folder)
    if needed > free:  # row 1678: a library replaced less than a minute ago may still have been held
        wait_for_space(folder, needed - free)
        free = free_bytes(folder)
    if needed > free:
        raise BackupSpaceError(
            sentence.said(
                "Not enough free space on the disk of the app's data folder: the export needs about {needed} there while it runs, and "
                "only {free} is free. Free up space on that disk. Another backup drive does not help.",
                needed=sentence.judged(human_bytes(needed)), free=sentence.judged(human_bytes(free)),
            )
        )


def _collect_side_members(tmp_dir: Path) -> list[MemberFile]:
    """Stage every non-corpus member into ``tmp_dir``, a :func:`_private_staging` folder (small copies, stable while
    they hash + encrypt). Custody is snapshotted PRESERVING its encryption state. Keys are always included (the
    volume backup is always encrypted; D2)."""
    from src.backup.artifact import (
        _ANNOTATIONS_DIR,
        _CUSTODY_DB,
        _KEYS_DIR,
        _store_bytes,
        annotation_files,
    )
    from src.backup.artifact import _LOG_FILES as LOG_FILES
    from src.backup.artifact import _STATE_FILES as STATE_FILES
    from src.database.connect import snapshot_preserving
    from src.monitoring.secret_scrub import scrubbed_copy

    base = data_dir()
    members: list[MemberFile] = []
    ann, keys = base / _ANNOTATIONS_DIR, base / _KEYS_DIR
    sources = [base / n for n in (*STATE_FILES, *LOG_FILES)] + (annotation_files(ann) if ann.is_dir() else [])  # never the held file (row 1079)
    _staging_room(tmp_dir, _store_bytes(base / _CUSTODY_DB) + sum(p.stat().st_size for p in sources if p.exists()))

    custody_src = base / _CUSTODY_DB
    if custody_src.exists():
        snap = tmp_dir / _CUSTODY_DB
        snapshot_preserving(custody_src, snap)
        members.append(MemberFile(_CUSTODY_DB, "custody", snap))

    def _stage(rel: str, role: str, src: Path) -> None:
        dst = tmp_dir / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        if role == "logs":
            # a record file that LEAVES the install: copied line by line through the scrub (a log an older build wrote can hold a key)
            scrubbed_copy(src, dst)
        else:
            shutil.copyfile(src, dst)  # not the source's read-only mark, which would keep the copy from being emptied and removed
            os.chmod(dst, 0o600)
        members.append(MemberFile(rel, role, dst))

    for name in STATE_FILES:
        p = base / name
        if p.exists():
            _stage(name, "state", p)
    for name in LOG_FILES:
        p = base / name
        if p.exists():
            _stage(f"logs/{name}", "logs", p)
    if ann.is_dir():
        for p in annotation_files(ann):
            _stage(p.relative_to(base).as_posix(), "annotations", p)
    if keys.is_dir():
        for p in sorted(keys.iterdir()):
            if p.is_file():
                _stage(p.relative_to(base).as_posix(), "keys", p)
    return members


# --------------------------------------------------------------------------- #
#  Emit
# --------------------------------------------------------------------------- #
@dataclass
class _EmitState:
    dest: Path
    passphrase: str
    volume_size: int
    chunk_size: int
    pool: dict[tuple[str, int], dict[str, Any]]
    building_path: Path
    key_check: str
    should_stop: Callable[[], bool] | None
    progress_cb: Callable[[dict[str, Any]], None] | None
    run_token: str = ""
    #: The marks in the names of the volumes this build wrote, over all its runs (a paused build is resumed under a new
    #: mark): the build's own record of what is its to remove, kept in the resume log.
    written_tokens: list[str] = field(default_factory=list)
    #: The parity files this build creates where there was none (their names are the same in every set, so a file that was
    #: there before is never this build's to remove).
    written_parity: list[str] = field(default_factory=list)
    phase: str = "members"
    reused: int = 0
    emitted: int = 0
    bytes_reused: int = 0
    bytes_emitted: int = 0

    def __post_init__(self) -> None:
        self.volumes: list[dict[str, Any]] = []

    def progress(self) -> None:
        if self.progress_cb is not None:
            self.progress_cb(
                {
                    "phase": self.phase,
                    "volumes_written": self.reused + self.emitted,
                    "volumes_reused": self.reused,
                    "volumes_emitted": self.emitted,
                    "bytes_written": self.bytes_emitted,
                    "bytes_reused": self.bytes_reused,
                }
            )

    def save_building(self, *, finalizing: bool = False) -> None:
        log: dict[str, Any] = {
            "kind": _BUILDING_KIND,
            "key_check": self.key_check,
            "volume_size": self.volume_size,
            "chunk_size": self.chunk_size,
            "volumes": self.volumes,
            "written_tokens": self.written_tokens,
            "written_parity": self.written_parity,
        }
        if finalizing:
            # R1043: written just before the finished manifest, so a log left beside a finished set (a stop between the
            # manifest and the log's removal) is never read as an unfinished build by the volume start route
            log["finalizing"] = True
        _write_json_atomic(self.building_path, log)

    def before_a_write(self) -> None:
        """Record this run's mark in the resume log BEFORE the first volume named with it exists, so a cancel after any stop
        knows the file. A run that has listed no volume yet keeps the previous run's list (an empty one would cost the next
        run every volume that run had written)."""
        if self.run_token in self.written_tokens:
            return
        self.written_tokens.append(self.run_token)
        previous = None if self.volumes else _building_log(self.building_path)
        if previous is None:
            self.save_building()
            return
        key_check = previous.get("key_check")
        log: dict[str, Any] = {
            "kind": _BUILDING_KIND,
            "key_check": key_check if isinstance(key_check, str) and re.fullmatch(r"[0-9a-f]*", key_check) else "",
            "volume_size": _whole_number(previous.get("volume_size")),
            "chunk_size": _whole_number(previous.get("chunk_size")),
            "volumes": _kept_entries(previous),
            "written_tokens": self.written_tokens,
            "written_parity": self.written_parity,
        }
        if previous.get("finalizing"):
            log["finalizing"] = True
        _write_json_atomic(self.building_path, log)

    def before_parity(self, names: Iterable[str]) -> None:
        """The same for the parity files: those of ``names`` that are not in the folder yet are this build's."""
        there = {*os.listdir(self.dest), *self.written_parity}
        self.written_parity.extend(n for n in names if n not in there)
        self.save_building()

    @contextmanager
    def unfinished_if_not_placed(self) -> Iterator[None]:
        """Around the write of the finished manifest: when it is not in place at the end, the log says again that the build
        is an unfinished one, so a cancel can clean it."""
        placed = False
        try:
            yield
            placed = True
        finally:
            if not placed:
                listed = _listed_names(self.dest)
                if listed is not None and not {v["name"] for v in self.volumes} <= listed:
                    with suppress(Exception):
                        self.save_building()


def _building_log(path: Path) -> dict[str, Any] | None:
    """A build's resume log, or ``None`` when there is none that can be read."""
    log = read_manifest_json(path, max_bytes=VOLUMES_MANIFEST_MAX_BYTES)
    return log if isinstance(log, dict) and log.get("kind") == _BUILDING_KIND else None


def _kept_entries(log: dict[str, Any]) -> list[dict[str, Any]]:
    """The volumes a resume log lists, each with the fields a build writes and nothing else: the log is on a drive anything
    may write to, and it is written again here."""
    kept: list[dict[str, Any]] = []
    entries = log.get("volumes")
    for v in entries if isinstance(entries, list) else []:
        if not _reusable_entry(v) or not isinstance(v["member"], str):
            continue
        texts = {k: v[k] for k in ("name", "member", "sha256", "plaintext_sha256")}
        try:
            "".join(texts.values()).encode("utf-8")
        except UnicodeEncodeError:
            continue
        kept.append({**texts, **{k: _whole_number(v.get(k, -1)) for k in ("slice", "bytes", "plaintext_bytes")}})
    return kept


def _written_tokens(log: dict[str, Any], dest: Path) -> list[str] | None:
    """The marks a resume log records, only those of the shape a run makes (the log is on a drive anything may write to).
    A log of a version that recorded none gives those of the volumes it names, ``None`` when whose they are cannot be told
    (:func:`_unrecorded_tokens`)."""
    if "written_tokens" not in log:
        return _unrecorded_tokens(log, dest)
    tokens = log["written_tokens"]
    own = {t for t in tokens if isinstance(t, str) and _RUN_TOKEN.fullmatch(t)} if isinstance(tokens, list) else set()
    return sorted(own) if len(own) <= _MOST_TOKENS else []


def _unrecorded_tokens(log: dict[str, Any], dest: Path) -> list[str] | None:
    """The marks of the volumes an earlier version's log names. It names the reused ones too, so only those the finished
    manifest does not list. ``None`` when that list cannot be told, and with no manifest there unless everything says that
    one run wrote it all and did not finish: one mark, no volume of the inner manifest (the last one written), no parity
    file, and no volume that the log does not name."""
    listed = _listed_names(dest)
    if listed is None:
        return None
    entries = _kept_entries(log)
    named = {str(v["name"]) for v in entries}
    tokens = sorted({m[1] for n in named - listed if (m := _VOLUME_FILE.fullmatch(n))})
    if not listed:
        there = os.listdir(dest)
        unnamed = any(n.endswith(".ooenc") and n not in named for n in there)
        finished = any(v["member"] == "manifest.json" for v in entries) or any(n.endswith(".oopar") for n in there)
        if finished or unnamed or len(tokens) > 1:
            return None
    return tokens


def _written_parity(log: dict[str, Any]) -> list[str]:
    """The parity files a resume log records as created by its build, only those of the names a build gives them."""
    names = log.get("written_parity")
    own = {n for n in names if isinstance(n, str) and _PARITY_FILE.fullmatch(n)} if isinstance(names, list) else set()
    return sorted(own) if len(own) <= _MOST_PARITY_FILES else []


def _emit_member(st: _EmitState, mf: MemberFile) -> dict[str, Any]:
    """Slice ``mf`` into volumes: hash each plaintext slice, REUSE the existing
    volume when both the slice hash and the on-disk ciphertext hash match the
    pool (checksum, never size/mtime), else encrypt + emit. The source file must
    be stable for the duration (side members are staged copies; the corpus is
    frozen by the writer gate)."""
    if mf.within is None:
        return _emit_open(st, mf, mf.path.stat().st_size, None)
    from src.backup.folder_backup import _open_within

    with _open_within(mf.within, mf.path) as own:
        return _emit_open(st, mf, os.fstat(own.fileno()).st_size, own)


def _emit_blob(st: _EmitState, mf: MemberFile, rel: str, left_out: list[dict[str, Any]]) -> dict[str, Any] | None:
    """:func:`_emit_member`, of a large public file; ``None`` when it is not in its folder any more, which ``left_out`` then says
    (nothing of it was written)."""
    from src.backup.folder_backup import SourceChanged, add_left_out, not_taken_now

    if mf.within is None:
        return _emit_member(st, mf)
    try:
        return _emit_member(st, mf)
    except SourceChanged:
        add_left_out(left_out, not_taken_now(mf.within, rel, mf.path))
        return None


def _emit_open(st: _EmitState, mf: MemberFile, size: int, own: BinaryIO | None) -> dict[str, Any]:
    """:func:`_emit_member`, of a file whose size is known; ``own``: the file, when it is open already."""
    n_slices = max(1, math.ceil(size / st.volume_size)) if size else 1
    whole = hashlib.sha256()
    vol_names: list[str] = []
    # Read through the descriptor kept for the file (R789): the corpus is the LIVE store, and closing a descriptor of our
    # own on it would drop every lock this process holds on it, letting another process write under the running app.
    from src.database import connect as _connect

    with _connect.store_file(mf.path) if own is None else contextlib.nullcontext(own) as fh:
        for i in range(n_slices):
            if st.should_stop is not None and st.should_stop():
                if st.volumes:  # never replace the previous run's resume log with an empty one
                    st.save_building()
                raise VolumeStopped("volume backup stopped")
            offset = i * st.volume_size
            slice_len = max(0, min(st.volume_size, size - offset))
            sh = hashlib.sha256()
            fh.seek(offset)
            remaining = slice_len
            while remaining:
                b = fh.read(min(st.chunk_size, remaining))
                if not b:
                    raise VolumeError(sentence.said("{mf_path} shrank while being backed up", mf_path=mf.path))
                sh.update(b)
                whole.update(b)
                remaining -= len(b)
            psha = sh.hexdigest()
            pooled = st.pool.get((mf.name, i))
            reuse_path = st.dest / str(pooled.get("name", "")) if pooled else None
            if (
                pooled is not None
                and reuse_path is not None
                and pooled.get("plaintext_sha256") == psha
                and _whole_number(pooled.get("plaintext_bytes", -1)) == slice_len
                and _is_regular_file(reuse_path)
                and _digest_matches(reuse_path, pooled.get("sha256"), max_bytes=listed_bytes(pooled))
            ):
                entry = {
                    "name": reuse_path.name,
                    "member": mf.name,
                    "slice": i,
                    "sha256": pooled["sha256"],
                    "bytes": reuse_path.stat().st_size,
                    "plaintext_bytes": slice_len,
                    "plaintext_sha256": psha,
                }
                st.reused += 1
                st.bytes_reused += slice_len
            else:
                # A run-unique name: never overwrite a volume the previous
                # complete manifest still references (crash-safe refresh).
                st.before_a_write()
                vname = _vol_name(mf.name, i, st.run_token)
                vpath = st.dest / vname
                tmp = st.dest / (vname + ".oopart")
                fh.seek(offset)
                consumed, csha = encrypt_stream_to_hashed(
                    fh, tmp, st.passphrase, limit=slice_len, chunk_size=st.chunk_size
                )
                if consumed != slice_len:
                    tmp.unlink(missing_ok=True)
                    raise VolumeError(sentence.said("{mf_path} changed size while being backed up", mf_path=mf.path))
                os.replace(tmp, vpath)
                entry = {
                    "name": vname,
                    "member": mf.name,
                    "slice": i,
                    "sha256": csha,
                    "bytes": vpath.stat().st_size,
                    "plaintext_bytes": slice_len,
                    "plaintext_sha256": psha,
                }
                st.emitted += 1
                st.bytes_emitted += slice_len
            st.volumes.append(entry)
            vol_names.append(str(entry["name"]))
            st.save_building()
            st.progress()
    return {
        "name": mf.name,
        "role": mf.role,
        "plaintext_bytes": size,
        "plaintext_sha256": whole.hexdigest(),
        "volumes": vol_names,
    }


def _whole_number(v: object) -> int | None:
    """``v`` as an int when a manifest on the drive gave a whole number (or its digits), else ``None`` (row 308)."""
    if isinstance(v, bool):
        return None
    try:
        return int(v)  # type: ignore[call-overload]
    except (TypeError, ValueError, OverflowError):
        return None


def _reusable_entry(v: object) -> bool:
    """Whether a previous manifest's volume entry has the shape this module writes (row 308).

    The destination is a drive anything may have written to, and an entry's ``name`` is joined to it and hashed
    before reuse: only a plain volume file name (:data:`_SAFE_VOL_NAME`, never ``..``, a separator or an absolute
    path such as ``/dev/zero``) is kept, with string digests and whole-number sizes. Every entry this module
    writes passes, so a sound set is reused exactly as before."""
    if not isinstance(v, dict) or not all(k in v for k in ("member", "slice", "sha256", "plaintext_sha256")):
        return False
    name = v.get("name")
    from src.backup.windows_names import segment_unsafe_here

    if not isinstance(name, str) or name in {".", ".."} or not _SAFE_VOL_NAME.fullmatch(name) or segment_unsafe_here(name):
        return False  # row 601: a name Windows reads as another file or a device is not a plain volume name there
    if not isinstance(v["sha256"], str) or not isinstance(v["plaintext_sha256"], str):
        return False
    return _whole_number(v["slice"]) is not None and _whole_number(v.get("plaintext_bytes", -1)) is not None


def _is_regular_file(p: Path) -> bool:
    """A regular file by ``lstat`` -- never a link, a pipe or a device, which hashing would follow or block on (row 308)."""
    try:
        return stat.S_ISREG(os.lstat(p).st_mode)
    except OSError:
        return False


def _load_reuse_pool(
    dest: Path, passphrase: str
) -> tuple[dict[tuple[str, int], dict[str, Any]], list[str]]:
    """Entries from a previous complete manifest + a previous run's building log,
    ONLY when their ``key_check`` proves the same passphrase (mixing passphrases
    would poison the set: reused volumes would not decrypt with the new one)."""
    pool: dict[tuple[str, int], dict[str, Any]] = {}
    notes: list[str] = []
    for fname in (MANIFEST_NAME, BUILDING_NAME):
        p = dest / fname
        if not p.exists():
            continue
        # Row 308: the destination is a drive anything may have written to. Its manifests are read like every
        # other untrusted manifest (R780): never through a link, never blocking on a pipe, bounded in size (by
        # the volume format's own ceiling, so no set the restore reads is refused here) and in nesting.
        m = read_manifest_json(p, max_bytes=VOLUMES_MANIFEST_MAX_BYTES)
        if not isinstance(m, dict):
            notes.append(f"unreadable {fname} at the destination ignored")
            continue
        kind = m.get("kind")
        if kind not in (STREAM_KIND, _BUILDING_KIND):
            notes.append(
                f"existing {kind or 'unknown'} set at the destination: no incremental "
                "reuse (older format); volumes are fully re-written"
            )
            continue
        if not _key_check_ok(m.get("key_check"), passphrase):
            notes.append(
                f"existing volumes ({fname}) were written under a DIFFERENT passphrase: "
                "nothing reused, full re-emission"
            )
            continue
        vols = m.get("volumes")
        for v in vols if isinstance(vols, list) else []:  # row 308: entries of another shape offer nothing
            if not _reusable_entry(v):
                continue
            try:
                pool[(str(v["member"]), int(v["slice"]))] = v
            except (TypeError, ValueError, OverflowError):
                continue
    return pool, notes


def _gc_orphan_volumes(dest: Path, manifest: dict[str, Any]) -> int:
    """After a successful finalize, remove volume/parity files the manifest does
    not reference (superseded generations from a refresh, slices of a shrunk
    member, an older format, a changed passphrase) plus leftover ``.oopart``
    temps. Runs ONLY once the new manifest is atomically in place — until then
    every file of the previous complete set stays untouched (crash-safe refresh).
    The manifest is the single source of truth for what the set contains."""
    referenced = {v["name"] for v in manifest.get("volumes") or []}
    par = manifest.get("parity") or {}
    referenced |= {pv["name"] for pv in par.get("volumes") or []}
    removed = 0
    for pattern in ("*.ooenc", "*.oopar", "*.oopart"):
        for p in dest.glob(pattern):
            if p.name not in referenced:
                p.unlink(missing_ok=True)
                removed += 1
    return removed


def _carried_record(dest: Path) -> tuple[list[str], list[str]]:
    """The marks and the parity files that the unfinished build this run goes on from recorded as its own. From a log written
    as its set was being finished, only when it has marks and the verified manifest there lists no volume with one of them, so
    it is an earlier backup's: otherwise the files may be a complete backup's by now."""
    log = _building_log(dest / BUILDING_NAME)
    if log is None:
        return [], []
    tokens = _written_tokens(log, dest) or []
    if log.get("finalizing"):
        listed = _listed_names(dest)
        if not tokens or not listed or any((m := _VOLUME_FILE.fullmatch(n)) and m[1] in tokens for n in listed):
            return [], []
    return tokens, _written_parity(log)


def _listed_names(dest: Path) -> set[str] | None:
    """Every volume and parity name the finished manifest at ``dest`` lists: empty when there is no manifest, ``None`` when
    there is one whose list cannot be told (unreadable for now, refused, not verified, or of another shape)."""
    try:
        os.lstat(dest / MANIFEST_NAME)
    except FileNotFoundError:
        return set()
    except (OSError, ValueError):
        return None
    try:
        m = load_manifest(dest)
        if m.get("kind") != STREAM_KIND or _manifest_signature_state(m) != "verified":
            return None
        entries = [*m["volumes"], *((m.get("parity") or {}).get("volumes") or [])]
        return {str(e["name"]) for e in entries} or None
    except Exception:  # noqa: BLE001 - whatever it is, the list is not known
        return None


def cleanup_cancelled_build(dest: Path | str) -> int:
    """An explicitly CANCELLED build's cleanup: remove the volumes and parity files this build itself wrote, by its own record of
    them, and its resume log. Nothing else in the folder is touched: never a manifest, never a volume the manifest there lists, never a file
    the record does not name. A first backup's partials vanish; a cancelled refresh leaves the earlier backup as it was,
    whether or not that backup can be read or verified at this moment. Returns how many files were removed.

    The record is the resume log: the marks of the build's runs and the parity files it creates, each written before the
    first file it names (:meth:`_EmitState.before_a_write`, :meth:`_EmitState.before_parity`); :func:`_written_tokens` says what an earlier version's log gives. A log written
    while the set was being finished says nothing about whose the volumes are now, so without a verified manifest beside it
    nothing is removed, and the same goes for an earlier version's log that cannot tell whose they are."""
    destp = Path(dest)
    log = _building_log(destp / BUILDING_NAME)
    if log is None:
        return 0
    listed = _listed_names(destp)
    try:
        tokens, there = _written_tokens(log, destp), os.listdir(destp)
    except OSError as exc:  # the drive went away: nothing can be told, and the log stays
        _LOG.warning("backup: a cancelled backup's folder could not be listed (%s)", type(exc).__name__)
        return 0
    if (log.get("finalizing") and not listed) or tokens is None:
        # Whose the volumes are cannot be told now: the log stays, so a later cancel can still tell.
        _LOG.warning("backup: a cancelled backup's files were left in place, a finished backup may need them")
        return 0
    own = set(tokens)
    names = {n for n in there if (m := _VOLUME_FILE.fullmatch(n)) and m[1] in own}
    names |= set(_written_parity(log)) & set(there)
    removed = 0
    refused = False
    for name in names - (listed or set()):
        try:
            if stat.S_ISDIR(os.lstat(destp / name).st_mode):
                continue  # no build writes a folder
            os.unlink(destp / name)
            removed += 1
        except FileNotFoundError:
            continue
        except OSError as exc:  # the drive refuses this one: the rest is still removed, and the log stays for another cancel
            refused = True
            _LOG.warning("backup: a cancelled backup's volume could not be removed (%s)", type(exc).__name__)
    if not refused:
        (destp / BUILDING_NAME).unlink(missing_ok=True)
    return removed


# --------------------------------------------------------------------------- #
#  DB-9: adaptive volume sizing (the parity ceiling)
# --------------------------------------------------------------------------- #
# The Reed-Solomon erasure parity is over GF(2^8) (src/backup/parity.py), so a set holds at
# most 255 data+parity volumes; at a FIXED 512 MiB that caps the corpus at ~128 GB — under
# the 5 TB mandate. Instead of fixing the SIZE, bound the COUNT: choose the volume size so the
# data-volume count N stays ~TARGET, keeping N+M comfortably under the ceiling at ANY scale
# while parity RAM stays band-bounded (independent of volume size). Below ~100 GB the 512 MiB
# floor wins, so the size — and every emitted volume — is BYTE-IDENTICAL to today.
TARGET_VOLUME_COUNT = 200        # data volumes to aim for; env OO_BACKUP_TARGET_VOLUMES
_NM_SAFETY_MARGIN = 240          # grow the size until N+M <= this (headroom under the 255 ceiling)


def _target_volume_count() -> int:
    try:
        return max(1, int(os.getenv("OO_BACKUP_TARGET_VOLUMES", str(TARGET_VOLUME_COUNT))))
    except ValueError:
        return TARGET_VOLUME_COUNT


def _adaptive_volume_size(
    member_sizes: list[int], parity_fraction: float, *, reserve_members: int = 2
) -> int:
    """Volume size that keeps the Reed-Solomon data+parity volume count (N+M) under the
    GF(2^8) 255-volume ceiling at ANY corpus size.

    The engine slices EACH member independently (``_emit_member``: ceil(size_m / vsize) per
    member), so the real data-volume count is the SUM of per-member ceils, NOT
    ceil(total/size) — a single division undercounts by up to one volume per member.
    ``member_sizes`` is every member known at sizing time (the corpus file + each side file);
    ``reserve_members`` covers members emitted AFTER sizing that are not in the list (the
    manifest.json member, a possible residual WAL member). M = max(1, ceil(parity_fraction *
    N)) mirrors write_parity (which always emits >= 1 parity volume).

    Start at max(512 MiB floor, ceil(total/TARGET)) so N is ~TARGET, then grow the size
    (shrinking every member's slice count) until N+M <= the safety margin. Below ~100 GB the
    floor wins -> byte-identical to the fixed 512 MiB behaviour. Terminates: the size only
    grows, capped at total (every member -> 1 slice; if the member COUNT alone exceeds the
    margin — hundreds of members — no size can help, and write_parity's own N+M<256 guard +
    the crash-safe finalize catch it without touching the previous backup)."""
    sizes = [s for s in member_sizes if s > 0]
    total = sum(sizes)
    if total <= 0:
        return VOLUME_SIZE_DEFAULT
    target = _target_volume_count()
    frac = max(0.0, parity_fraction)
    reserve = max(0, reserve_members)
    vsize = max(VOLUME_SIZE_DEFAULT, math.ceil(total / target))
    while True:
        n = sum(max(1, math.ceil(s / vsize)) for s in sizes) + reserve
        m = max(1, math.ceil(frac * n))
        if n + m <= _NM_SAFETY_MARGIN or vsize >= total:
            return vsize
        vsize = int(vsize * 1.1) + 1  # grow ~10% to shrink each member's slice count


def _previous_volume_size(dest: Path) -> int | None:
    """The volume_size recorded by the previous COMPLETE manifest at ``dest`` (for the
    tier-crossing note), or None when there is no readable prior set."""
    p = dest / MANIFEST_NAME
    if not p.exists():
        return None
    m = read_manifest_json(p, max_bytes=VOLUMES_MANIFEST_MAX_BYTES)  # row 308: the hardened read
    v = m.get("volume_size") if isinstance(m, dict) else None
    if v is None or isinstance(v, bool):
        return None
    try:
        return int(v)
    except (TypeError, ValueError, OverflowError):
        return None


# --------------------------------------------------------------------------- #
#  Write
# --------------------------------------------------------------------------- #
def write_stream_backup(
    dest_dir: Path | str,
    passphrase: str,
    *,
    include_newsletters: bool = True,
    volume_size: int | None = None,
    parity_fraction: float = 0.1,
    should_stop: Callable[[], bool] | None = None,
    progress_cb: Callable[[dict[str, Any]], None] | None = None,
    corpus_source: CorpusSource | None = None,
    side_members: list[MemberFile] | None = None,
    include_blobs: Iterable[str] | None = None,
    include_lanes: bool = False,
) -> dict[str, Any]:
    """Build (or incrementally refresh / resume) an oo-volumes-2 set at ``dest_dir``.

    See the module docstring for the guarantees. ``corpus_source``/``side_members``
    are seams for tests and benches; production uses the live store + data dir.
    Returns a measured summary (volumes reused/emitted, gate-held seconds, wall).

    ``include_blobs`` (S6.2, default none) names the large public categories to carry
    INSIDE the artifact -- see :func:`collect_blob_members` for why it is opt-in and what
    it costs. Passing none leaves the output byte-identical to before it existed.

    ``include_lanes`` (R729, default off) carries the living-source stores this build can
    also merge back (``lane_merge.MERGEABLE_KINDS``) as ``lanes/<kind>.db`` members, each a
    consistent snapshot keeping its own encryption -- see :func:`collect_lane_members`."""
    if not passphrase:
        raise VolumeError("the volume backup is always encrypted: a passphrase is required")
    explicit_vsize = volume_size is not None  # an explicit size is honoured; else DB-9 adapts
    vsize = volume_size or VOLUME_SIZE_DEFAULT
    if vsize < 1024:
        raise VolumeError("volume size too small")
    if corpus_source is None:
        _wait_for_parts_start()
    t0 = time.monotonic()
    dest = Path(dest_dir)
    dest.mkdir(parents=True, exist_ok=True)
    sweep_stale_backup_temps(dest)
    notes: list[str] = []
    pool, pool_notes = _load_reuse_pool(dest, passphrase)
    notes.extend(pool_notes)
    resumed = bool(pool) and (dest / BUILDING_NAME).exists()
    own_tokens, own_parity = _carried_record(dest)

    leftovers = sweep_neighbour_exports(dest, should_stop=should_stop)
    gate_held_s = 0.0
    with _private_staging() as private, _drive_staging(dest) as tmp_dir:
        try:
            st = _EmitState(
                dest=dest,
                passphrase=passphrase,
                volume_size=vsize,
                chunk_size=_CHUNK,
                pool=pool,
                building_path=dest / BUILDING_NAME,
                written_tokens=own_tokens,
                written_parity=own_parity,
                key_check=_key_check(passphrase),
                should_stop=should_stop,
                progress_cb=progress_cb,
                run_token=secrets.token_hex(3),
            )
            # Export stage boundaries into the run journal. The export's only
            # measurements today are wall_s and gate_held_s for the WHOLE run, both
            # returned in memory on the success path -- so "the export seems fine"
            # has never been checked against anything. durable=False inside the
            # freeze window: those milestones fire while the process-wide write gate
            # is held (see runlog._write).
            def _ms(ev: str, name: str, **kw) -> None:
                from src.backup import runlog

                runlog.milestone(ev, name=name, durable=kw.pop("durable", True), **kw)

            _ms("stage_begin", "export:collecting")
            st.phase = "collecting"
            st.progress()
            # Materialise the signing key BEFORE the side members are collected, as the
            # zip writer does (artifact._build_backup_zip): a first-ever export on an
            # install that has no key yet must carry the very key that signs it. The
            # envelope creates it anyway, but only AFTER collection -- so the first
            # export had one volume fewer than every later one, and a restore of it
            # onto a new machine did not carry the identity that signed it (J4).
            from src.reporting.evidence import load_or_create_signing_key

            load_or_create_signing_key()
            side = side_members if side_members is not None else _collect_side_members(private.path)
            # Blobs ride the SAME emit path as any other member -- sliced, encrypted,
            # parity-covered, checksum-verified on reassembly -- so nothing about the
            # artifact's guarantees is special-cased for them. They are collected apart
            # only so the manifest can carry the placement index the restore needs.
            files_left_out: list[dict[str, Any]] = []
            blob_pairs = collect_blob_members(include_blobs or (), left_out=files_left_out)
            blobs = [mf for mf, _ in blob_pairs]
            # Lanes ride as ordinary side members (sliced, encrypted, parity-covered) and are
            # snapshotted HERE, before the sizing and the disk preflight that must count them.
            lane_pairs = collect_lane_members(tmp_dir) if include_lanes else []
            if lane_pairs:
                side = [*side, *(mf for mf, _ in lane_pairs)]
            side_sizes = [m.path.stat().st_size for m in side]
            blob_sizes = [m.path.stat().st_size if m.size is None else m.size for m in blobs]
            # Blob bytes enter BOTH the adaptive volume sizing and the disk preflight.
            # They are the largest members by orders of magnitude, so omitting them from
            # the sizing would blow the GF(2^8) N+M ceiling that sizing exists to respect,
            # and omitting them from the preflight would promise a backup the drive cannot
            # hold -- a refusal after 20 GB of writing is not a refusal.
            side_sizes = [*side_sizes, *blob_sizes]
            # R873: the live corpus's segment files ride beside the shared file. Their sizes enter the sizing and the
            # free-space checks, kept apart from the side members (they are written after the corpus member, and a copy
            # path copies them too); the files themselves are taken with the shared file (_SegmentHold). An injected
            # source (tests, benches) is a file of its own and carries no segments.
            live_corpus = corpus_source is None
            segment_sizes: list[int] = []
            if live_corpus:
                from src.backup import segment_members

                segment_sizes = segment_members.estimated_sizes()
            side_bytes = sum(side_sizes)
            segment_bytes = sum(segment_sizes)

            def _set_phase(label: str) -> None:
                st.phase = label
                st.progress()

            def _on_stopped() -> None:
                # A run that emitted nothing yet must not overwrite the previous run's resume log
                # with an empty one: a stop during the copy would cost the next run every volume
                # the stopped run before it had written.
                if st.volumes:
                    st.save_building()

            run_side_members = {m.name for m in side} | {m.name for m in blobs}

            def _reuse_credit(corpus_member: str) -> int:
                """Bytes of existing volumes this run COULD reuse as they are: every pool entry of a
                side member or blob this run carries (not the corpus, not a member it no longer
                has, not the old envelope, which is always re-emitted) whose file is still on the
                drive. A member that changed is counted and then re-emitted, so this is a bound."""
                total = 0
                for (member, _slice), v in pool.items():
                    if member == corpus_member or member not in run_side_members:
                        continue
                    try:
                        total += (dest / str(v.get("name", ""))).stat().st_size
                    except OSError:
                        continue
                return total

            src = (
                corpus_source
                if corpus_source is not None
                else _live_corpus_source(
                    tmp_dir,
                    include_newsletters,
                    notes,
                    _LiveHooks(
                        side_bytes=side_bytes,
                        segment_bytes=segment_bytes,
                        parity_fraction=parity_fraction,
                        should_stop=should_stop,
                        set_phase=_set_phase,
                        milestone=_ms,
                        on_stopped=_on_stopped,
                        reuse_credit=_reuse_credit,
                    ),
                )
            )
            # The live store's size THROUGH the log, not the main file's: a log that holds
            # growth leaves the file short (see _logical_db_bytes). A source without one (an
            # injected test/bench source) is its file.
            corpus_bytes = (
                src.logical_bytes
                if src.logical_bytes is not None
                else src.path.stat().st_size
            )
            if not explicit_vsize:
                # DB-9: size volumes so N+M stays under the GF(2^8) parity ceiling at any scale
                # (byte-identical below ~100 GB where the 512 MiB floor wins). Size against the
                # REAL per-member volume count (each member slices independently), NOT
                # ceil(total/size), which undercounts by up to one volume per member. Update
                # BOTH vsize (recorded in the manifest) and st.volume_size (drives the slicing)
                # BEFORE the first _emit_member, so a torn manifest can never mislabel the size.
                adaptive = _adaptive_volume_size([*side_sizes, *segment_sizes, corpus_bytes], parity_fraction)
                if adaptive != vsize:
                    prev_vsize = _previous_volume_size(dest)
                    vsize = st.volume_size = adaptive
                    notes.append(
                        f"adaptive volume sizing: {adaptive // (1024 * 1024)} MiB volumes so the "
                        f"Reed-Solomon N+M stays under the GF(2^8) 255-volume ceiling at "
                        f"{(corpus_bytes + side_bytes + segment_bytes) / (1024 ** 3):.1f} GiB "
                        f"(target ~{_target_volume_count()} data volumes)"
                    )
                    if prev_vsize is not None and prev_vsize != adaptive:
                        notes.append(
                            f"volume size changed {prev_vsize // (1024 * 1024)} -> "
                            f"{adaptive // (1024 * 1024)} MiB (the corpus crossed a size tier): "
                            "this run re-emits all volumes; the previous complete backup is "
                            "replaced atomically only on success (never orphaned mid-run)"
                        )
            _preflight_dest(
                dest,
                corpus_bytes,
                side_bytes + segment_bytes,
                parity_fraction,
                # After a copy the corpus volumes earn no credit (an encrypted copy re-encrypts
                # with fresh IVs, and the previous set stays on disk until the final swap), but
                # the volumes of every other member are reused as they are and still do.
                reuse_possible=bool(pool),
                credit_except_corpus=(
                    _reuse_credit(src.member_name)
                    if (src.snapshot is not None or src.rewrites_corpus)
                    else None
                ),
            )

            _ms("stage_end", "export:collecting")
            members_out: list[dict[str, Any]] = []
            _ms("stage_begin", "export:side_members", n=len(side))
            st.phase = "members"
            for mf in side:
                e = _emit_member(st, mf)
                members_out.append(e)
                private.drop(mf.path)

            _ms("stage_end", "export:side_members")

            # THE PLACEMENT INDEX. `members` carries the bytes (and is what reassembly
            # reads); `file_members` says where each one goes back on a restore. Kept as
            # a separate block rather than extra keys on `members` so the restore's
            # placement step iterates exactly the members it is allowed to place -- a
            # loop over `members` filtered by role would place whatever a hostile manifest
            # chose to label "blob", including the corpus.
            file_members: list[dict[str, Any]] = []
            if blob_pairs:
                _ms("stage_begin", "export:blob_members", n=len(blob_pairs))
                st.phase = "large files"
                for mf, where in blob_pairs:
                    if (made := _emit_blob(st, mf, where["rel"], files_left_out)) is None:
                        continue
                    members_out.append(made)
                    file_members.append(
                        {
                            **where,
                            "bytes": made["plaintext_bytes"],
                            "sha256": made["plaintext_sha256"],
                        }
                    )
                _ms("stage_end", "export:blob_members")
                if file_members:
                    notes.append(
                        f"{len(file_members)} large public files ("
                        + ", ".join(sorted({fm["category"] for fm in file_members}))
                        + ") ride inside this artifact; they are encrypted and parity-covered "
                        "like every other member, which is what makes it one portable thing "
                        "and what it costs over copying them as-is"
                    )
            st.phase = "corpus (writes paused)"
            st.progress()
            # THE GATE WINDOW, split three ways. It is one `with src.freeze()`
            # spanning the corpus member, the residual WAL member and _corpus_facts
            # -- and _corpus_facts runs full table counts plus a hash chain, all
            # while the process-wide write lock is held. Reported as one number,
            # there is no way to tell which of the three the operator waited on.
            _ms("stage_begin", "export:gate_window")
            gate_t0 = time.monotonic()
            wal_member: str | None = None
            seg_inv = None
            with src.freeze() as frozen:
                # A late copy (a reader appeared after the probe) replaces the live file as the
                # stream; an old-format source still yields a residual WAL path (or None).
                late_copy = frozen if isinstance(frozen, SnapshotCopy) else None
                wal_path = None if late_copy is not None else frozen
                corpus_path = late_copy.path if late_copy is not None else src.path
                if late_copy is not None:
                    st.phase = "corpus (from a temporary copy)"
                    st.progress()
                _ms("stage_begin", "export:corpus_member", durable=False)
                ce = _emit_member(st, MemberFile(src.member_name, "corpus", corpus_path))
                ce["sqlcipher"] = src.encrypted
                members_out.append(ce)
                _ms("stage_end", "export:corpus_member", durable=False)
                if wal_path is not None:
                    _ms("stage_begin", "export:wal_member", durable=False)
                    we = _emit_member(
                        st, MemberFile(src.member_name + "-wal", "corpus-wal", wal_path)
                    )
                    we["sqlcipher"] = src.encrypted
                    members_out.append(we)
                    wal_member = we["name"]
                    notes.append(
                        "the live WAL could not fully checkpoint (a long reader was "
                        "active); the residual WAL rides as a member and is folded "
                        "back in at restore"
                    )
                    _ms("stage_end", "export:wal_member", durable=False)
                _ms("stage_begin", "export:corpus_facts", durable=False)
                stats, arev = _corpus_facts(corpus_path, key=src.facts_key)
                _ms("stage_end", "export:corpus_facts", durable=False)
                if live_corpus:
                    seg_inv = _emit_segment_members(st, members_out, include_newsletters, _ms, src.segments)
            gate_held_s = time.monotonic() - gate_t0
            # A copy was made (before the sizing, or late inside the freeze): the gate was held
            # only by the window that decided to copy, not for the copy or the stream, so say
            # that figure, and report the copy's own seconds and bytes beside it.
            snap = late_copy or src.snapshot
            if snap is not None:
                gate_held_s = snap.gate_held_s
            _ms("stage_end", "export:gate_window", seconds=round(gate_held_s, 3))

            _ms("stage_begin", "export:finalizing")
            st.phase = "finalizing"
            st.progress()
            if seg_inv is not None:
                notes.extend(seg_inv.notes())
            envelope = _build_envelope(members_out, src, stats, arev, notes, segments=seg_inv)
            env_path = private.path / "manifest.json"
            env_path.write_text(
                json.dumps(envelope, ensure_ascii=False, indent=1), encoding="utf-8"
            )
            members_out.append(
                _emit_member(st, MemberFile("manifest.json", "manifest", env_path))
            )

            vman: dict[str, Any] = {
                "kind": STREAM_KIND,
                "created_at": datetime.now(UTC).isoformat(timespec="seconds"),
                "volume_size": vsize,
                "chunk_size": _CHUNK,
                "key_check": st.key_check,
                "corpus_member": src.member_name,
                "corpus_encrypted": src.encrypted,
                "wal_member": wal_member,
                "plaintext_bytes": sum(int(m["plaintext_bytes"]) for m in members_out),
                "members": members_out,
                "file_members": file_members,
                # R784: a model-cache member's leading ``hub/`` is the Hugging Face hub cache folder
                # itself (src.backup.hf_layout.HF_LAYOUT). Absent when the artifact carries none.
                **({"hf_layout": HF_LAYOUT} if any(fm.get("category") == "hf_models" for fm in file_members) else {}),
                **({"files_left_out": files_left_out} if files_left_out else {}),
                "volumes": st.volumes,
                "parity": None,
                "notes": notes,
            }

            # CRASH-SAFE FINALIZE: build the fully-signed (+parity) manifest in
            # memory and swap the canonical dest/volumes.json exactly ONCE. The
            # previous complete backup's signed manifest stays intact at the
            # canonical path until that single atomic replace — so an interrupt,
            # a kill, OR a parity failure (e.g. the GF(2^8) N+M ceiling at very
            # large corpora) leaves the previous backup fully verifiable and
            # restorable, and no UNSIGNED manifest is ever written to the
            # canonical path. Volumes carry per-run names, so
            # superseded ones are garbage-collected only AFTER the swap.
            parity: dict[str, Any] | None = None
            from src.backup.parity import parity_available

            if parity_available():
                _ms("stage_begin", "export:parity")
                st.phase = "parity"
                st.progress()
                from src.backup.parity import names_to_write, write_parity

                st.before_parity(names_to_write(len(st.volumes), parity_fraction))
                # Records parity into vman in memory + writes the .oopar files;
                # never touches dest/volumes.json (write_manifest=False).
                parity = write_parity(
                    dest,
                    parity_fraction=parity_fraction,
                    manifest=vman,
                    write_manifest=False,
                )
                _ms("stage_end", "export:parity")

            if lane_pairs:
                # R729: which members are living-source stores, and how to open them. Only
                # when there are some, so a lane-less set's manifest is unchanged. A build that
                # predates the key stages these members, checks their hashes and ignores them.
                vman["lane_members"] = [entry for _, entry in lane_pairs]
            # Sign LAST so the signature covers the parity block too, then swap
            # the canonical manifest atomically as the single commit point.
            vman.pop("signature", None)
            vman["signature"] = _sign_manifest(vman)
            st.save_building(finalizing=True)
            with st.unfinished_if_not_placed():
                _write_json_atomic(dest / MANIFEST_NAME, vman)
            final = vman
            _ms("stage_end", "export:finalizing")
            (dest / BUILDING_NAME).unlink(missing_ok=True)
            gc_removed = _gc_orphan_volumes(dest, final)

            return {
                "envelope": envelope,
                "format": STREAM_KIND,
                "volumes": len(st.volumes),
                "volumes_reused": st.reused,
                "volumes_emitted": st.emitted,
                "bytes_reused": st.bytes_reused,
                "bytes_emitted": st.bytes_emitted,
                "plaintext_bytes": vman["plaintext_bytes"],
                "corpus_bytes": corpus_bytes,
                "corpus_encrypted": src.encrypted,
                "parity": parity,
                "parity_available": parity_available(),
                "dest": str(dest),
                "resumed": resumed,
                "orphans_removed": gc_removed,
                "gate_held_s": round(gate_held_s, 3),
                "snapshot_s": round(snap.seconds, 3) if snap is not None else None,
                "snapshot_bytes": snap.bytes if snap is not None else None,
                "wall_s": round(time.monotonic() - t0, 3),
                "notes": notes,
                "leftover_build_folders": leftovers,
            }
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)


def _volumes_need(corpus_bytes: int, side_bytes: int, parity_fraction: float) -> int:
    """What the finished volume set needs on the destination. ``(1 + parity)``: the data volumes
    plus the Reed-Solomon parity volumes. ``1.02``: generic slack (the envelope's own overhead is
    about 16 bytes per 4 MiB chunk, ~0.0004 %, so this is not that). ``64 MiB``: the fixed small
    members (manifest, key check, metadata). A BOUND, not a prediction."""
    needed = int((corpus_bytes + side_bytes) * (1.0 + max(0.0, parity_fraction)) * 1.02)
    return needed + 64 * 1024 * 1024


def _preflight_snapshot(
    dest: Path,
    copy_bytes: int,
    side_bytes: int,
    parity_fraction: float,
    *,
    side_written: bool = False,
    credit: int = 0,
    transient_bytes: int = 0,
    segment_bytes: int = 0,
    segment_copies: bool = False,
) -> None:
    """Refuse loudly BEFORE the temporary copy of the corpus is made, so a drive that cannot hold
    it is told so now and not after twelve minutes of copying. The copy and the volume set exist
    at the same time (the copy goes in the ``finally`` at the end of the run, not before the
    parity step, so this is a safe upper bound). The corpus volumes earn no reuse credit (the copy
    re-encrypts an encrypted store with fresh IVs, and the previous set stays on disk until the
    final swap), but the volumes of every OTHER member, which an incremental run reuses as they
    are, do: ``credit`` is their size, so a destination already holding hundreds of GB of reusable
    blobs is not asked for them again (never more than the side members' own size). A LATE copy
    (``side_written``) is taken after the side members and blobs are on the drive, so their bytes
    are not asked for again either, and ``credit`` does not apply to it: it counts those same
    bytes. The message is ``preflight_free_space``'s own shape: how much is needed, how much is
    free and where, and what to do (free space or choose another location)."""
    from src.backup.artifact import preflight_free_space

    # R873: the segment files are written after the corpus member, never before a late copy, so they are asked for like
    # the corpus; where they are copied too (``segment_copies``) the copies sit beside the shared copy until the end.
    need = _volumes_need(copy_bytes + segment_bytes, side_bytes, parity_fraction)
    side_part = int(side_bytes * 1.02)
    # The side members and blobs are either already on the drive (a LATE copy: their bytes are
    # written, and the old volumes that ``credit`` counts are those same bytes) or, early, are
    # reused as they are up to their own size. One of the two, never both: taking both off asked
    # for the copy alone, then the corpus volumes and the parity hit a full drive.
    need -= side_part if side_written else min(max(0, credit), side_part)
    # ``transient_bytes`` is room used beside the copy BEFORE the volumes exist (the encrypted
    # newsletter filter's journal, merged index and rewrite), so the peak is the larger of the two
    # moments, not their sum.
    needed = copy_bytes + (segment_bytes if segment_copies else 0) + max(need, transient_bytes)
    preflight_free_space(
        dest, needed, what="volume backup (it first makes a temporary copy of your data)", suggest_volume=False
    )


def _preflight_dest(
    dest: Path,
    corpus_bytes: int,
    side_bytes: int,
    parity_fraction: float,
    *,
    reuse_possible: bool,
    credit_except_corpus: int | None = None,
) -> None:
    """Refuse loudly up front when the destination clearly lacks room. Existing
    volumes count toward the budget ONLY when they can actually be reused — a
    passphrase change (or an unreadable manifest) re-emits everything while the
    previous set stays on disk until the finalize garbage-collects it, so the
    budget must then cover both generations at once. After a temporary copy of the corpus
    (``credit_except_corpus`` given) only the volumes of the OTHER members are credited."""
    from src.backup.artifact import preflight_free_space

    needed = _volumes_need(corpus_bytes, side_bytes, parity_fraction)
    if reuse_possible:
        existing = 0
        if credit_except_corpus is not None:
            # Never more than the other members' own size: a member that shrank since the last run
            # leaves old volumes the new run will not reuse (the cap the late snapshot check has).
            existing = min(max(0, credit_except_corpus), int(side_bytes * 1.02))
        else:
            for p in dest.glob("*.ooenc"):
                try:
                    existing += p.stat().st_size
                except OSError:  # pragma: no cover
                    continue
        needed = max(needed - existing, int(corpus_bytes * max(0.0, parity_fraction)))
    preflight_free_space(dest, needed, what="volume backup", suggest_volume=False)


def _build_envelope(
    members_out: list[dict[str, Any]],
    src: CorpusSource,
    stats: dict[str, Any],
    alembic_rev: str | None,
    notes: list[str],
    *,
    segments: Any = None,
) -> dict[str, Any]:
    """The signed oo-backup-2 manifest envelope, carried as the ``manifest.json``
    member — same schema as the zip artifact so the staging/merge path reads it
    unchanged; ``container``/``corpus_encrypted`` are additive facts. ``segments`` (R873)
    is the corpus segment inventory; its block is added only when there is one, so a
    corpus without segment files writes exactly the manifest it always did."""
    from src.backup.artifact import BACKUP_SCHEMA, _excluded_inventory
    from src.reporting.evidence import (
        canonical_bytes,
        load_or_create_signing_key,
        public_key_hex,
    )
    from src.utils.export_envelope import app_version

    key = load_or_create_signing_key()
    manifest = {
        "backup_schema": BACKUP_SCHEMA,
        "app_version": app_version(),
        "alembic_rev": alembic_rev,
        "created_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "encrypted": True,
        "keys_included": True,
        "container": STREAM_KIND,
        "corpus_member": src.member_name,
        "corpus_encrypted": src.encrypted,
        "members": [
            {
                "name": m["name"],
                "role": m["role"],
                "sha256": m["plaintext_sha256"],
                "bytes": m["plaintext_bytes"],
                "sqlcipher": bool(m.get("sqlcipher")),
            }
            for m in members_out
        ],
        "excluded": _excluded_inventory(),
        "corpus": stats,
        "notes": list(notes),
    }
    if segments is not None:
        emitted = {
            int(m["name"][len(_seg_prefix()):]): m
            for m in members_out
            if m.get("role") == "corpus-segment"
        }
        manifest["segments"] = segments.manifest_block(emitted)
    return {
        "manifest": manifest,
        "signature": key.sign(canonical_bytes(manifest)).hex(),
        "public_key": public_key_hex(key),
        "algorithm": "ed25519",
    }


# --------------------------------------------------------------------------- #
#  Verify
# --------------------------------------------------------------------------- #
def verify_stream_backup(
    src_dir: Path | str, passphrase: str | None = None
) -> dict[str, Any]:
    """End-to-end verification of a volume set WITHOUT touching the live corpus.

    Without a passphrase: manifest signature, every data + parity volume checksum,
    member/slice structure, orphan files — nothing decrypted, nothing written.
    With the passphrase: additionally stream-decrypts EVERY volume into a hash
    sink (still nothing written), checks each member's whole-plaintext checksum,
    and cross-checks the signed inner envelope's member hashes against the volume
    manifest. Reports exactly which volumes are bad and whether parity can still
    recover them."""
    src = Path(src_dir)
    m = load_manifest(src)
    if m.get("kind") == STREAM_KIND:
        _require_safe_manifest_names(m)
        _require_each_volume_read_once(m, src)
        _require_distinct_member_names(m)
    report: dict[str, Any] = {
        "kind": m.get("kind"),
        "ok": True,
        "problems": [],
        # Row 348: one {code, params} per entry of `problems`, in the same order, so a
        # reader can say each problem in its own language. `problems` stays as it was
        # (English, for API callers and the P0 check); params are data (member and
        # volume names, an exception's scrubbed words), never translated.
        "problem_codes": [],
        "bad_volumes": [],
        "missing_volumes": [],
        "volumes": len(m.get("volumes") or []),
        "signature": None,
        "parity": None,
        "decrypted": False,
        **said(
            "method",
            "manifest signature + per-volume ciphertext SHA-256 + structure; "
            "with the passphrase every volume is stream-decrypted into a hash "
            "sink and member/envelope checksums are cross-checked",
        ),
    }

    def _fail(problem: str, code: str, **params: str) -> None:
        report["ok"] = False
        report["problems"].append(problem)
        report["problem_codes"].append({"code": code, "params": params})

    if m.get("kind") == STREAM_KIND:
        state = _manifest_signature_state(m)
        report["signature"] = state
        # R800: a verified signature shows the index is unchanged since this key signed it,
        # never where the set came from; say whose key it is, compared with this
        # installation's own, and nothing more.
        from src.backup.artifact import signer_relation, this_installation_key

        sig = m.get("signature")
        signer = str(sig.get("public_key") or "") if state == "verified" and isinstance(sig, dict) else ""
        report["signer_key"] = signer or None
        # the live state is known here: "unsigned" or "bad-signature" when it did not verify
        report["signed_by"] = signer_relation(signer, this_installation_key()) if signer else state
        if state != "verified":
            what = "is not signed" if state == "unsigned" else "signature does not match its content"
            _fail(
                f"the volume manifest {what}, so the set's index cannot be relied on "
                "(an interrupted finalize, or a change after it was written); re-run the backup",
                "manifest-unsigned" if state == "unsigned" else "manifest-bad-signature",
            )
    else:
        report["signature"] = "not-applicable (oo-volumes-1 sets are unsigned)"
        report["signer_key"] = None
        report["signed_by"] = "unsigned"

    status = verify_volume_set(src)
    report["bad_volumes"] = status["bad"]
    report["missing_volumes"] = status["missing"]
    if status["bad"]:
        bad_list = ", ".join(sorted(status["bad"]))
        _fail("corrupt or missing data volumes: " + bad_list, "bad-volumes", volumes=bad_list)

    par = m.get("parity")
    bad_parity: list[str] = []
    if par:
        for pv in par.get("volumes") or []:
            if not _plain_volume_name(pv.get("name") if isinstance(pv, dict) else None):
                bad_parity.append(str(pv.get("name") if isinstance(pv, dict) else pv))  # a path: never read (row 312)
                continue
            p = src / pv["name"]
            if not p.exists() or not _digest_matches(p, pv.get("sha256"), max_bytes=listed_bytes(pv)):
                bad_parity.append(pv["name"])
        usable = int(par.get("count", 0)) - len(bad_parity)
        report["parity"] = {
            "volumes": int(par.get("count", 0)),
            "bad": bad_parity,
            "tolerance_remaining": max(0, usable),
        }
        if bad_parity:
            par_list = ", ".join(sorted(bad_parity))
            _fail(
                "corrupt parity volumes (data may be intact but protection is "
                "reduced — re-run the backup to regenerate parity): " + par_list,
                "bad-parity",
                volumes=par_list,
            )
        report["recoverable"] = bool(status["bad"]) and len(status["bad"]) <= max(0, usable)
    else:
        report["recoverable"] = False

    if m.get("kind") == STREAM_KIND:
        vol_by_name = {v["name"]: v for v in m.get("volumes") or []}
        for mm in m.get("members") or []:
            for vname in mm.get("volumes") or []:
                if vname not in vol_by_name:
                    _fail(
                        f"member {mm['name']} references a volume missing from the index: {vname}",
                        "member-volume-unindexed",
                        member=str(mm["name"]),
                        volume=str(vname),
                    )
        known = set(vol_by_name) | {pv["name"] for pv in (par or {}).get("volumes") or []}
        orphans = sorted(
            p.name
            for p in list(src.glob("*.ooenc")) + list(src.glob("*.oopar"))
            if p.name not in known
        )
        if orphans:
            report["orphans"] = orphans  # informational: not part of the set

    if passphrase and m.get("kind") == STREAM_KIND and not status["bad"]:
        if not _key_check_ok(m.get("key_check"), passphrase):
            # R803 (row 349): the passphrase check is a token stored IN the volume list, so its failing proves a wrong
            # passphrase only when that list is exactly what this installation signed -- anyone who changes the set can
            # write a token of their own and re-sign the list with their own key. The ONE shared R795 helper decides;
            # every other case says the two causes could not be told apart, and the set is never reported intact.
            why = _why_the_volume_list_is_not_ours(m)
            if why is None:
                _fail("the passphrase does not match this volume set", "passphrase-mismatch")
            else:
                _fail(UNCHECKED_VERIFY_PASSPHRASE.format(reason=why), "passphrase-unchecked", reason=why)
        else:
            report["decrypted"] = True
            envelope_bytes: bytearray | None = None
            for mm in m.get("members") or []:
                h = hashlib.sha256()
                collect: bytearray | None = (
                    bytearray() if mm.get("name") == "manifest.json" else None
                )

                def _sink(b: bytes, _h: Any = h, _c: bytearray | None = collect) -> None:
                    _h.update(b)
                    if _c is not None:
                        _c.extend(b)

                try:
                    for vname in mm.get("volumes") or []:
                        # Never through a link, and only bytes whose checksum is the manifest's (row 329).
                        decrypt_stream(
                            src / vname, _sink, passphrase, follow_links=False, **_volume_checked(m, vname)
                        )
                except EncryptionError as exc:
                    # The report goes back to every caller that holds the passphrase (the volume-verify
                    # job serves it on an endpoint, the P0 check writes it into a file the debug bundle
                    # carries), and this line holds the exception's own words, so they are scrubbed where
                    # the line is made: of the passphrase handed in AND of every one the process holds
                    # (the corpus's, which a backup under another key does not name), and a text that
                    # cannot be checked is the exception's class and none of its words. The member's
                    # name and the sentence around them stay as they are.
                    from src.monitoring.secret_scrub import exception_text

                    reason = exception_text(exc, passphrase, typed=False)
                    _fail(
                        f"member {mm['name']} failed to decrypt: {reason}",
                        "member-decrypt-failed",
                        member=str(mm["name"]),
                        reason=str(reason),
                    )
                    continue
                if h.hexdigest() != mm.get("plaintext_sha256"):
                    _fail(
                        f"member {mm['name']} failed its whole-plaintext checksum",
                        "member-checksum-mismatch",
                        member=str(mm["name"]),
                    )
                if collect is not None:
                    envelope_bytes = collect
            if envelope_bytes is not None:
                report.update(_crosscheck_envelope(bytes(envelope_bytes), m))
                if report.get("envelope_signature") == "bad-signature" or report.get(
                    "envelope_mismatches"
                ):
                    _fail("the signed inner envelope does not match the volume index", "envelope-mismatch")
    return report


def _crosscheck_envelope(env_bytes: bytes, vman: dict[str, Any]) -> dict[str, Any]:
    """Verify the inner oo-backup-2 envelope signature and tie its member hashes
    to the volume manifest's (the defense against a consistently-rewritten index)."""
    out: dict[str, Any] = {}
    try:
        envelope = loads_unique(env_bytes.decode("utf-8"))
        if gives_a_field_twice(envelope):  # only its ``manifest`` is signed
            raise RepeatedFieldError
    except RepeatedFieldError:  # row 1489
        return {"envelope_signature": "bad-signature", "envelope_mismatches": [REPEATED_FIELD]}
    except ValueError:
        return {"envelope_signature": "bad-signature", "envelope_mismatches": ["unparseable"]}
    manifest = envelope.get("manifest") or {}
    state = "unsigned"
    if envelope.get("signature") and envelope.get("public_key"):
        try:
            from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

            from src.reporting.evidence import canonical_bytes

            pub = Ed25519PublicKey.from_public_bytes(bytes.fromhex(envelope["public_key"]))
            pub.verify(bytes.fromhex(envelope["signature"]), canonical_bytes(manifest))
            state = "verified"
        except Exception:  # noqa: BLE001
            state = "bad-signature"
    out["envelope_signature"] = state
    env_members = {mm["name"]: mm for mm in manifest.get("members") or []}
    mismatches: list[str] = []
    for mm in vman.get("members") or []:
        name = mm.get("name")
        if name == "manifest.json":
            continue  # the envelope cannot list itself
        em = env_members.get(name)
        if em is None:
            mismatches.append(f"{name}: absent from the signed envelope")
        elif em.get("sha256") != mm.get("plaintext_sha256"):
            mismatches.append(f"{name}: envelope/index checksum disagreement")
    out["envelope_mismatches"] = mismatches
    return out


# --------------------------------------------------------------------------- #
#  Read / restore staging
# --------------------------------------------------------------------------- #
# R795: the early check names a passphrase wrong only when it can trust the backup's list of volumes. That list carries
# the public key it was signed with, so a valid signature alone proves nothing about who wrote it: anyone who changes a
# volume can re-sign the list with a key of their own. Only a signature by THIS installation's own key makes "these are
# exactly the bytes the backup wrote" a fact, and only that fact turns "does not open" into "wrong passphrase". Every
# other case is still refused, in words that say the two causes could not be told apart and why.
WRONG_BACKUP_PASSPHRASE = (
    "wrong passphrase for this backup: its first volume matches the list of volumes signed by this installation but "
    "does not open with the passphrase given. Nothing was read past that volume and nothing was changed on this computer."
)
UNCHECKED_BACKUP_PASSPHRASE = (
    "could not check the passphrase for this backup: its first volume does not open with the passphrase given, and the "
    "backup's list of volumes could not be authenticated ({reason}), so a wrong passphrase cannot be told apart from a "
    "changed backup. Nothing was read past that volume and nothing was changed on this computer."
)
# R803: the verify screen's form of the same refusal. Its check is the token stored in the list of volumes, not the
# first volume, so it says so; the reasons are R795's own four.
UNCHECKED_VERIFY_PASSPHRASE = (
    "could not check the passphrase for this backup: the passphrase check stored in its list of volumes does not open "
    "with the passphrase given, and that list could not be authenticated ({reason}), so a wrong passphrase cannot be "
    "told apart from a changed backup"
)
REASON_UNSIGNED = "this backup has no signature"
REASON_BAD_SIGNATURE = "its signature does not match its list of volumes"
REASON_OTHER_INSTALLATION = (
    "this backup was signed by another installation (for example another computer), so this one cannot confirm its list"
)
REASON_OWN_KEY_UNREADABLE = "this installation's own signing key could not be read"
UNCHECKED_REASONS = (REASON_UNSIGNED, REASON_BAD_SIGNATURE, REASON_OTHER_INSTALLATION, REASON_OWN_KEY_UNREADABLE)


class NeedsRepair(VolumeError):
    """A set with a bad or missing volume, read with ``repair=False`` (row 422 P1): nothing was written to its folder."""


class WrongBackupPassphrase(EncryptionError):
    """The first volume is exactly what this installation signed, and it does not open: the passphrase is wrong."""


class BackupPassphraseUnchecked(EncryptionError):
    """The first volume does not open, and the list it was checked against cannot be trusted: no verdict, still refused."""

    def __init__(self, reason: str) -> None:
        super().__init__(UNCHECKED_BACKUP_PASSPHRASE.format(reason=reason))
        self.reason = reason


def _why_the_volume_list_is_not_ours(m: dict[str, Any]) -> str | None:
    """None when the manifest is signed, validly, by this installation's own key; else the plain reason it is not.

    The key is read, never created (``is_this_installations_key`` -> ``existing_public_key_hex``): a check that wrote a
    key to answer would change the installation it is checking against."""
    state = _manifest_signature_state(m)
    if state == "unsigned":
        return REASON_UNSIGNED
    if state != "verified":
        return REASON_BAD_SIGNATURE
    from src.reporting.evidence import is_this_installations_key

    # R801: the one check, which compares the keys as bytes (case and spacing aside) and counts a key a restore placed
    # as another installation's while its restored-key marker exists
    same = is_this_installations_key(m["signature"].get("public_key"))
    if same is None:
        return REASON_OWN_KEY_UNREADABLE
    return None if same else REASON_OTHER_INSTALLATION


def _passphrase_verdict(src: Path, m: dict[str, Any], passphrase: str) -> tuple[str, str | None]:
    """``("wrong", None)``, ``("unchecked", reason)`` or ``("none", None)``: see ``_refuse_a_wrong_backup_passphrase``."""
    vol_by_name = {v.get("name"): v for v in m.get("volumes") or []}
    first = next((v for mm in m.get("members") or [] for v in mm.get("volumes") or [] if v in vol_by_name), None)
    if first is None:
        return "none", None
    path = src / first
    if path.is_symlink() or not path.is_file():
        return "none", None  # a link is never followed out of the chosen folder; the restore refuses it by name
    # One read answers both questions (row 329): the checksum is taken over the very bytes the key failed on, through one
    # handle, so a file swapped in, or rewritten, for the key check and put back for the checksum can never make the right
    # passphrase read as wrong.
    try:
        opens, digest = stream_key_opens_or_digest(
            path, passphrase, follow_links=False, max_bytes=volume_expectation(vol_by_name[first])["expect_bytes"]
        )
    except (EncryptionError, OSError):
        # an unreadable header, or a refused open, is no verdict on the key: the restore's own pass reports it
        return "none", None
    if opens or digest != vol_by_name[first].get("sha256"):
        return "none", None
    reason = _why_the_volume_list_is_not_ours(m)
    return ("wrong", None) if reason is None else ("unchecked", reason)


def _refuse_a_wrong_backup_passphrase(src: Path, m: dict[str, Any], passphrase: str) -> None:
    """Refuse a wrong backup passphrase in seconds, before the checksum pass reads the whole set.

    Until this check a wrong passphrase was found only when the reassembly decrypted the first volume, AFTER every volume
    of the set had been hashed: on a large set, many minutes to learn about a typo, and in a queue of backups, that many
    minutes per backup. The check opens the first chunk of the first volume the first member uses. When it opens, the key
    is right. When it does not, the volume's checksum against the manifest tells the two causes apart, but only when the
    manifest itself can be trusted (R795): signed, validly, by this installation's own key. Then the restore stops with
    "wrong passphrase". A manifest that is unsigned, badly signed or signed by another key cannot tell a wrong passphrase
    from a changed backup, so the restore stops with "could not check" and the reason. A volume that is damaged or
    missing gives no verdict and the restore goes on, so the checksum pass and parity recovery deal with it exactly as
    before: this check never refuses a set that the full path could have restored."""
    verdict, reason = _passphrase_verdict(src, m, passphrase)
    if verdict == "unchecked" and reason:
        raise BackupPassphraseUnchecked(reason)
    if verdict == "wrong":
        raise WrongBackupPassphrase(WRONG_BACKUP_PASSPHRASE)


def backup_passphrase_check(src_dir: Path | str, passphrase: str) -> tuple[str, str | None]:
    """``("wrong", None)``, ``("unchecked", reason)`` or ``("none", None)`` for the volume set at ``src_dir``.

    The import queue asks this of every backup before its run starts, so a typo in one backup's passphrase is found before
    anything is merged, rather than failing that backup halfway through and discarding the work of the backups staged with
    it: since row 1231 that backup is left out of the run, named with the reason, and the others go ahead (the start is
    refused only when none would be left). ``wrong``: the first volume is exactly what this installation signed and does
    not open. ``unchecked``: it does not open and the list it matches cannot be trusted (R795), and the reason is named. Anything
    this cannot read (no manifest, another kind of set, a damaged volume) answers ``none``: the restore itself reports
    those, exactly as before."""
    src = Path(src_dir)
    try:
        m = load_manifest(src)
        if m.get("kind") != STREAM_KIND:
            return "none", None
        _require_safe_manifest_names(m)
        # The restore's own volume checks first (a link, a volume listed twice): this runs before the run is started, so
        # it must not read anything the restore itself would refuse to read.
        _require_each_volume_read_once(m, src)
        _require_distinct_member_names(m)
        return _passphrase_verdict(src, m, passphrase)
    except Exception:  # noqa: BLE001 - no verdict: the restore reads the set itself and says what is wrong with it
        return "none", None


def backup_key_opens(src_dir: Path | str, passphrase: str) -> bool:
    """True only when ``passphrase`` (never empty) opens the first volume of the streamed set at ``src_dir``. It runs the
    same checks as :func:`backup_passphrase_check` and reads one chunk, and it writes nothing. Row 422 P1 asks this before
    staging the next backup early: nothing is staged for a backup whose passphrase this run does not hold."""
    if not passphrase:
        return False
    src = Path(src_dir)
    try:
        m = load_manifest(src)
        if m.get("kind") != STREAM_KIND:
            return False
        _require_safe_manifest_names(m)
        _require_each_volume_read_once(m, src)
        _require_distinct_member_names(m)
        vol_by_name = {v.get("name"): v for v in m.get("volumes") or []}
        first = next((v for mm in m.get("members") or [] for v in mm.get("volumes") or [] if v in vol_by_name), None)
        if first is None:
            return False
        path = src / first
        if path.is_symlink() or not path.is_file():
            return False
        opens, _digest = stream_key_opens_or_digest(
            path, passphrase, follow_links=False, max_bytes=volume_expectation(vol_by_name[first])["expect_bytes"]
        )
        return bool(opens)
    except Exception:  # noqa: BLE001 - no answer is "does not open": the item stages at its own turn, as before
        return False


def backup_passphrase_is_wrong(src_dir: Path | str, passphrase: str) -> bool:
    """True only when ``backup_passphrase_check`` names the passphrase wrong (see there)."""
    return backup_passphrase_check(src_dir, passphrase)[0] == "wrong"


def read_stream_backup(
    src_dir: Path | str,
    passphrase: str,
    staging_root: Path | None = None,
    *,
    corpus_passphrase: str | None = None,
    include_merge_budget: bool = True,
    should_stop: Callable[[], bool] | None = None,
    reserve_bytes: int = 0,
    reserve_what: str = "",
    repair: bool = True,
) -> StagedArtifact:
    """Verify + (parity-)recover + reassemble an oo-volumes-2 set into a staged
    artifact the additive merge engine consumes. Streams member by member
    (bounded RAM); an encrypted corpus/custody member is converted to the
    plaintext staged copy the merge requires — the only plaintext materialization,
    inside the transient ``.restore-*`` staging. Raises loudly on anything that
    cannot be verified.

    ``should_stop`` is asked between volumes and raises :class:`VolumeStopped` (the staging goes with it).
    ``reserve_bytes`` is space another job still needs on the same drive (row 422 P1: the previous item's merge, when
    this set is staged under it); the free-space preflight counts it, and its refusal names ``reserve_what``. With a
    reserve the free space is asked again before every volume (the other job keeps writing), and a shortfall stops the
    staging with the same refusal. ``repair=False`` refuses a set with a bad or missing volume (:class:`NeedsRepair`)
    instead of writing recovered volumes into its folder: a staging taken ahead leaves the repair to the item's turn."""
    src = Path(src_dir)
    m = load_manifest(src)
    if m.get("kind") != STREAM_KIND:
        raise VolumeError(sentence.said(
            "not an {STREAM_KIND} set (kind={kind!r})",
            STREAM_KIND=sentence.judged(STREAM_KIND),
            kind=m.get('kind'),
        ))
    _require_safe_manifest_names(m)
    _require_each_volume_read_once(m, src)
    _require_distinct_member_names(m)
    sig_state = _manifest_signature_state(m)
    if sig_state == "bad-signature":
        raise VolumeError(
            "the volume manifest fails its signature check — the set's index has "
            "been altered or corrupted; refusing to restore from it"
        )

    # Stage-A timing (field-feedback Session A §4, "instrument first"): the
    # four sub-steps of a volume-set restore have genuinely different cost
    # profiles on a large set -- verify/parity-recover can read the WHOLE set,
    # reassembly is per-volume decrypt+copy, prepare_corpus_files is where the
    # SQLCipher sqlcipher_export() plaintext conversion lives (likely the
    # single most expensive step on a big encrypted corpus), and finalize is
    # the manifest signature + per-member hash re-check.
    stage_a_timings: dict[str, float] = {}
    t0 = time.monotonic()
    _refuse_a_wrong_backup_passphrase(src, m, passphrase)
    stage_a_timings["passphrase_check"] = round(time.monotonic() - t0, 3)
    t0 = time.monotonic()
    status = verify_volume_set(src, should_stop=should_stop)
    if status["bad"] and not repair:
        raise NeedsRepair("a volume of this backup is damaged or missing; it is repaired at its own turn")
    if status["bad"]:
        from src.backup.parity import recover_volumes

        unrepaired = (
            recover_volumes(m, status["bad"], out_dir=src) if m.get("parity") else status["bad"]
        )
        segment_lost = _segment_members_only(m, unrepaired) if unrepaired else frozenset()
        if unrepaired and segment_lost is None:
            raise VolumeError(
                sentence.said(
                    "corrupt or missing volumes that could not be recovered: {unrepaired}",
                    unrepaired=sentence.joined(", ", sorted(unrepaired)),
                )
            )
    else:
        segment_lost = frozenset()
    stage_a_timings["verify_and_parity_recover"] = round(time.monotonic() - t0, 3)

    root = staging_root or data_dir()
    _preflight_staging(
        root, m, include_merge_budget=include_merge_budget, reserve_bytes=reserve_bytes, reserve_what=reserve_what
    )
    staging = make_restore_staging(root)  # R829 (B): private, 0700, a new name
    with active_staging(staging):
        try:
            write_owner_marker(staging)
            t1 = time.monotonic()
            from src.backup.artifact import member_path

            vol_by_name = {v["name"]: v for v in m.get("volumes") or []}
            left_to_write = [_staging_bytes(m)]
            # Every member checksum-verified here, with the digest and size it was found to have. The volume index read
            # here is not signed, so its word alone never exempts a member: the staged artifact's check holds each one
            # to the SIGNED manifest (a converted corpus member, or a corpus segment not hashed twice, R873).
            reassembled: dict[str, tuple[str, int]] = {}
            for mm in m.get("members") or []:
                if mm.get("name") in (segment_lost or ()):
                    # R873: a corpus segment whose volumes could not be recovered is not staged; the restore goes on and
                    # names it, with its article count, as not restored (the signed manifest's role is checked again).
                    continue
                out_path = member_path(staging, mm["name"])
                if out_path is None:  # verify refused it already; never joined
                    raise VolumeError(sentence.said(
                        "unsafe member path in the volume manifest: {mm_name!r}",
                        mm_name=mm['name'],
                    ))
                private_mkdirs(out_path.parent)
                h = hashlib.sha256()
                # What a member may write is the plaintext size its manifest declares, the size the staging preflight
                # counted: a member whose volumes decrypt to more is refused at that size, never let fill the disk (R686).
                budget = [int(mm.get("plaintext_bytes") or 0)]
                # never through a link at a member's name (row 313); owner read and write only (R829 B)
                with create_new(out_path, mode=STAGING_FILE_MODE) as fout:
                    for vname in mm.get("volumes") or []:
                        if should_stop is not None and should_stop():
                            raise VolumeStopped("the restore staging was stopped")
                        if reserve_bytes > 0:
                            from src.backup.artifact import preflight_free_space

                            preflight_free_space(root, left_to_write[0] + int(reserve_bytes), what=reserve_what or "restore staging", suggest_volume=False,
                                                 should_stop=should_stop)
                        if vname not in vol_by_name:
                            raise VolumeError(
                                sentence.said(
                                    "member {mm_name} references an unknown volume {vname}",
                                    mm_name=mm['name'],
                                    vname=vname,
                                )
                            )

                        def _sink(
                            b: bytes, _f: Any = fout, _h: Any = h, _left: list[int] = budget, _n: str = mm["name"]
                        ) -> None:
                            _left[0] -= len(b)
                            left_to_write[0] -= len(b)
                            if _left[0] < 0:
                                raise VolumeError(
                                    sentence.said(
                                        "member {n} holds more data than the backup's manifest declares; refusing to go on",
                                        n=_n,
                                    )
                                )
                            _f.write(b)
                            _h.update(b)

                        # Never through a link, and only bytes whose checksum is the manifest's: a volume swapped,
                        # rebuilt or rewritten since the checksum pass is refused, whatever its inode (row 329).
                        decrypt_stream(
                            src / vname, _sink, passphrase, follow_links=False, **_volume_checked(m, vname)
                        )
                if h.hexdigest() == mm.get("plaintext_sha256"):  # a guard clause keeps the loop's back-edge inside the try (src/utils/interrupts.py)
                    reassembled[str(mm["name"])] = (h.hexdigest(), int(mm.get("plaintext_bytes") or 0) - budget[0])
                    continue
                if is_segment_member(mm):
                    out_path.unlink(missing_ok=True)  # R873: named as damaged when the staged artifact is checked
                    continue
                raise VolumeError(
                    sentence.said(
                        "member {mm_name} failed its plaintext checksum after reassembly",
                        mm_name=mm['name'],
                    )
                )
            stage_a_timings["reassemble"] = round(time.monotonic() - t1, 3)

            if should_stop is not None and should_stop():
                raise VolumeStopped("the restore staging was stopped")
            t2 = time.monotonic()
            verified_absent = _prepare_staged_corpus_files(staging, m, passphrase, corpus_passphrase)
            stage_a_timings["prepare_corpus_files"] = round(time.monotonic() - t2, 3)
            from src.backup.artifact import _finalize_staged

            t3 = time.monotonic()
            staged = _finalize_staged(
                staging, was_encrypted=True, verified_absent=verified_absent, reassembled=reassembled,
                segments_allowed=True,
            )
            stage_a_timings["finalize"] = round(time.monotonic() - t3, 3)
            if segment_restore_needed(staged.manifest):
                # R873: each corpus segment of the backup, checked and folded into the staged shared file (or named as
                # not restored), before a plaintext corpus is sealed, so no segment file stays in the staging.
                from src.backup.segment_restore import fold_segments
                from src.database.connect import get_passphrase

                t4 = time.monotonic()
                fold_segments(staged, [corpus_passphrase, get_passphrase(), passphrase])
                stage_a_timings["corpus_segments"] = round(time.monotonic() - t4, 3)
            from src.backup.artifact import seal_staged_members

            if should_stop is not None and should_stop():
                raise VolumeStopped("the restore staging was stopped")
            seal_staged_members(staged, stage_a_timings)  # R829 A2: a corpus not encrypted in its backup; A1 already keyed
            staged.stage_a_timings = stage_a_timings
            from src.backup.artifact import give_key_passphrases

            give_key_passphrases(staged, corpus_passphrase, passphrase)
            # The placement index travels with the staged artifact so the caller that
            # commits the restore can put the large files back without re-reading (or
            # re-trusting) the volume manifest. The bytes themselves are already in
            # staging AND already checksum-verified by the reassembly loop above.
            staged.file_members = list(m.get("file_members") or [])
            # R729: the living-source members, merged by the caller once the corpus has.
            # kept(): a filtered comprehension in a frame of its own (src/utils/interrupts.py).
            staged.lane_members = kept(m.get("lane_members") or [], lambda e: isinstance(e, dict))
            return staged
        except Exception:
            shutil.rmtree(staging, ignore_errors=True)
            from src.backup.staged_key import forget_under

            forget_under(staging)  # its keys go with the folder (R829 A)
            raise


def segment_restore_needed(manifest: dict[str, Any] | None) -> bool:
    """Whether the signed manifest lists corpus segments or carries any member it calls a segment: either way the fold
    runs, so a segment member is folded, refused or removed, and never left in the staging (R873)."""
    m = manifest or {}
    return isinstance(m.get("segments"), dict) or any(
        isinstance(mm, dict) and mm.get("role") == "corpus-segment" for mm in m.get("members") or []
    )


def _segment_members_only(m: dict[str, Any], volumes: Iterable[str]) -> frozenset[str] | None:
    """The members the lost ``volumes`` belong to when every one of them is a corpus segment (R873: a segment is not a
    critical member, so the restore goes on without it), else None (the set is refused as before)."""
    lost = set(volumes)
    hit: set[str] = set()
    for mm in m.get("members") or []:
        if lost.intersection(mm.get("volumes") or ()):
            if not is_segment_member(mm):
                return None
            hit.add(str(mm.get("name")))
    named = {v for mm in m.get("members") or [] for v in (mm.get("volumes") or ())}
    if lost - named:  # a lost volume no member names: nothing to blame it on, refuse as before
        return None
    return frozenset(hit)


def _volume_checked(m: dict[str, Any], name: str) -> dict[str, Any]:
    """What the decrypt of volume ``name`` must find (row 329): the ciphertext SHA-256 and size the manifest gives it,
    the ones the checksum pass held the file to. No digest is ``""``, which no file hashes to, so the volume is refused
    rather than read unchecked; no whole-number size leaves the read unbounded, as before."""
    for v in m.get("volumes") or []:
        if isinstance(v, dict) and v.get("name") == name:
            return volume_expectation(v)
    return {"expect_sha256": "", "expect_bytes": None}


def _require_each_volume_read_once(m: dict[str, Any], src: Path | None = None) -> None:
    """A volume belongs to one member and is read once, and every declared size is a real size (R686).

    A manifest that lists a volume twice in its registry, or in one or more members' lists, would have it
    decrypted and written again past every declared size. "Twice" is judged the way the disk judges it: names
    that differ only by case or a trailing dot or space are one file on FAT, exFAT, NTFS and APFS, a volume that
    is a symbolic link is refused, and two names that are one file (a hard link) are one volume. A negative or
    non-integer ``plaintext_bytes`` is refused too, because the staging preflight sums those sizes: one member
    declaring minus what another declares would cancel it out of the free-space check. Refused before anything is
    read."""
    from src.backup.volumes import require_unique_volumes

    for owner in [m, *(m.get("members") or [])]:
        if "plaintext_bytes" not in owner:
            continue
        n = owner.get("plaintext_bytes")
        if isinstance(n, bool) or not isinstance(n, int) or n < 0:
            raise VolumeError("the backup's manifest declares a size that is not a whole number of bytes; refusing to read it")
    names = [str(v.get("name") or "") for v in m.get("volumes") or []]
    require_unique_volumes(names)
    require_unique_volumes(vname for mm in m.get("members") or [] for vname in mm.get("volumes") or [])
    if src is None:
        return
    seen: dict[tuple[int, int], str] = {}
    for name in names:
        p = Path(src) / name
        if p.is_symlink():
            raise VolumeError(sentence.said("the volume {name} is a link to another file; refusing to read it", name=name))
        try:
            st = p.lstat()  # never through a link swapped in since the look above (row 329)
        except OSError:
            continue  # a missing volume is the verify step's to report (and parity's to recover)
        if not st.st_ino:
            continue  # a filesystem that reports no file identity (some FAT drives on Windows): the name checks above still hold
        key = (st.st_dev, st.st_ino)
        if key in seen:
            raise VolumeError(sentence.said(
                "the volumes {value} and {name} are the same file; refusing to read it twice",
                value=seen[key],
                name=name,
            ))
        seen[key] = name


def backup_manifest_refusal(src_dir: Path | str) -> str | None:
    """The reason the restore would refuse this volume set's manifest outright, or None.

    The import queue asks this of every backup before its run starts (row 97). A manifest that names an unsafe path,
    lists a volume twice or points at a link is refused by the restore before it reads anything, whatever the
    passphrase, so that backup can never import. Found inside a run, it fails there and discards the backups staged in
    the same checkpoint group with it; found here, the start is refused with the backup and the reason named, and the
    run starts without it. Only these structural checks answer, the same two the restore runs first, so they cannot
    disagree with it: anything else that cannot be read (no manifest, a missing or damaged volume that parity may
    still recover) answers None and is left to the restore, exactly as before. Reads the manifest and stats the
    volumes; opens no volume."""
    src = Path(src_dir)
    try:
        m = load_manifest(src)
    except RepeatedFieldManifest as exc:  # row 1489: the restore refuses it whatever the passphrase, so it is said before the run
        from src.monitoring.secret_scrub import record_text

        return record_text(exc)
    except Exception:  # noqa: BLE001 - no verdict: the restore reads the set itself and says what is wrong with it
        return None
    if m.get("kind") != STREAM_KIND:
        return None
    try:
        _require_safe_manifest_names(m)
        _require_each_volume_read_once(m, src)
        _require_distinct_member_names(m)
    except VolumeError as exc:
        from src.monitoring.secret_scrub import record_text

        return record_text(exc)  # a volume name and why (the restore's own sentence), scrubbed as every record is
    except Exception:  # noqa: BLE001 - a manifest of an unexpected shape: the restore reports it
        return None
    return None


def _preflight_staging(
    root: Path, m: dict[str, Any], *, include_merge_budget: bool = True, reserve_bytes: int = 0, reserve_what: str = ""
) -> None:
    """Staging needs: every member's plaintext + a plaintext conversion of an
    encrypted corpus/custody member + (in the app's restore flow, where a merge
    follows) the merge's working copy of the live DB. A caller that only STAGES
    (the benchmark's round-trip probe) passes ``include_merge_budget=False`` —
    each step preflights what it will actually do, never less."""
    from src.backup.artifact import preflight_free_space

    total = _staging_bytes(m)
    if include_merge_budget:
        try:
            from src.backup.sqlite_backup import live_db_path

            p = live_db_path()
            total += p.stat().st_size if p.exists() else 0
        except Exception:  # noqa: BLE001 - no live store (fresh install): staging-only
            pass
    preflight_free_space(
        root, total + max(0, int(reserve_bytes)) + 64 * 1024 * 1024, what=reserve_what or "restore staging",
        suggest_volume=False,
    )


def _staging_bytes(m: dict[str, Any]) -> int:
    """What staging the set writes: every member's plaintext, plus the keyed copy a plaintext corpus is sealed into."""
    members = m.get("members") or []
    total = sum(int(mm.get("plaintext_bytes", 0)) for mm in members)
    if not m.get("corpus_encrypted"):
        # R829 A2: a plaintext corpus is sealed into a keyed copy beside it before the plaintext goes. An encrypted one
        # is read as it is (A1), with no second copy.
        corpus = next((mm for mm in members if mm.get("role") == "corpus"), None)
        if corpus:
            total += int(corpus.get("plaintext_bytes", 0))
    # R873: each corpus segment's rows are folded into the staged shared file, which grows by about the segment while the
    # segment file is still there (it goes once folded), and a plaintext corpus is then sealed with them in it.
    segs = [int(mm.get("plaintext_bytes", 0)) for mm in members if mm.get("role") == "corpus-segment"]
    if segs:
        total += sum(segs) + (max(segs) if not m.get("corpus_encrypted") else 0)
    return total


def _prepare_staged_corpus_files(
    staging: Path, m: dict[str, Any], passphrase: str, corpus_passphrase: str | None
) -> frozenset[str]:
    """Fold a carried WAL, convert SQLCipher members (corpus/custody) to the
    plaintext staged copies the merge engine reads, and return the member names
    whose bytes were verified during reassembly but then removed to reclaim disk."""
    from src.database.connect import get_passphrase, is_encrypted_file

    verified_absent: set[str] = set()
    corpus_member = str(m.get("corpus_member") or "corpus.db")
    wal_member = m.get("wal_member")
    cpath = staging / corpus_member
    keys = [k for k in (corpus_passphrase, get_passphrase(), passphrase) if k]

    if m.get("corpus_encrypted"):
        # R829 A1: the encrypted member is never exported to plaintext. It is opened as it is, with the passphrase that
        # opens it (which also folds a carried WAL into it), and every later reader opens it with that key.
        _adopt_encrypted_member(cpath, keys)
        target = staging / "corpus.db"
        if cpath != target:
            from src.backup import staged_key

            key = staged_key.key_for(cpath)
            staged_key.forget(cpath)
            os.replace(cpath, target)
            if key is not None:
                staged_key.register(target, key)
        for suffix in ("-wal", "-shm"):
            cpath.with_name(cpath.name + suffix).unlink(missing_ok=True)
        verified_absent.add(corpus_member)
        if wal_member:
            verified_absent.add(str(wal_member))
    elif wal_member and (staging / str(wal_member)).exists():
        _fold_plain_wal(cpath)
        (staging / str(wal_member)).unlink(missing_ok=True)
        cpath.with_name(cpath.name + "-shm").unlink(missing_ok=True)
        verified_absent.add(str(wal_member))
        # folding the WAL legitimately rewrote the staged corpus AFTER its bytes
        # were checksum-verified during reassembly — exempt it from the re-check.
        verified_absent.add(corpus_member)

    custody = staging / "custody_log.db"
    if custody.exists() and is_encrypted_file(custody):
        _adopt_encrypted_member(custody, keys)  # R829 A3: as the corpus, never exported
        # Folding its log may have rewritten it after its bytes were verified during reassembly.
        verified_absent.add("custody_log.db")
    return frozenset(verified_absent)


def _fold_plain_wal(db_path: Path) -> None:
    import sqlite3

    con = sqlite3.connect(str(db_path))
    try:
        con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        con.commit()
    finally:
        con.close()


def _no_key_opens(last: str | None = None) -> str:
    return (
        "the corpus member is SQLCipher-encrypted and none of the available "
        "passphrases open it — the backup carries the source store's own "
        "encryption; pass that passphrase (corpus_passphrase) to restore"
        + (f" (opening it also failed with {last}, which is not a wrong passphrase)" if last else "")
    )


def _adopt_encrypted_member(src: Path, keys: list[str]) -> None:
    """R829 A1: register the staged encrypted member under the passphrase that opens it, never writing a plaintext
    byte. Fails loudly (naming the fix) when none opens it, and as "in use" when another program holds it."""
    from src.backup.staged_key import StagedKeyError, adopt_member

    try:
        opened = adopt_member(src, keys)
    except StagedKeyError:
        raise VolumeError(member_in_use(src.name)) from None
    except OSError as exc:  # file trouble is named by its class; its words (a path) are not carried
        raise VolumeError(_no_key_opens(type(exc).__name__)) from None
    if not opened:
        raise VolumeError(_no_key_opens()) from None


