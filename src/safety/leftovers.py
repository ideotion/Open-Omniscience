"""Row 1497: the unencrypted files "Encrypt this corpus" leaves behind, found, named, and erased one at a time when the person asks.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

THE FAULT. The passphrase encrypts the app's databases. Copies the app made of them while they were unencrypted (a copy kept by the
encryption itself, a restore's safety copy, what a repair or a rebuild kept, what a stopped backup or restore left), the anchor book
and the signing keys stayed readable beside them, and the panel said everything was encrypted.

WHAT THIS DOES. :func:`find` lists them: exact names only, one shape per writer (:data:`SHAPES`, and the folders of :data:`FOLDERS`), in
the places the app writes to, never through a link. What a file IS comes from the file, never from its name: SQLite's plain header means
not encrypted; "encrypted" only when the held passphrase opens it (R821); anything else is "could not be checked" and is listed too. An
encrypted file is not listed. :func:`erase` erases ONE of them, the one the person chose and confirmed, by its place, its name and the
identity it was listed with.

WHAT IS NEVER OFFERED. The anchor book and the signing keys: the app uses them. A copy that may be the only good one: a copy of a
database is erased only when that very database opens with the passphrase and passes its check; a restore's safety copy only by the rule
of :mod:`src.backup.own_net` (kept while it was made after the last import that completed and was checked). A file still in use. There is
no "erase all", and nothing here runs by itself.

STATED LIMITS. A copy moved or made elsewhere by the person is not found; nor is the old file of a link an earlier version replaced
(row 1505). An overwrite cannot promise that an SSD, or a file system that copies on write, keeps no old block.
"""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import logging
import os
import re
import secrets
import stat
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from src.backup import own_net
from src.database.file_identity import places
from src.monitoring.secret_scrub import log_failure

_LOG = logging.getLogger("safety.leftovers")

PLAINTEXT = "plaintext"
UNKNOWN = "unknown"
ENCRYPTED = "encrypted"

# --- what a file is, by its exact name -------------------------------------------------------------------------------------
PRE_ENCRYPT = "pre_encrypt"
PRE_RESTORE = "pre_restore"
DAMAGED = "damaged"
PRE_REBUILD = "pre_rebuild"
REPAIR_WORK = "repair_work"
REBUILD_WORK = "rebuild_work"
REPLACED = "replaced"
EXPORT = "export"
OLD_PART = "old_part"
WORK_FOLDER = "work_folder"
COPY_WORK = "copy_work"
ANCHORS = "anchors"
KEY = "key"

_S = r"[0-9]{8}T[0-9]{6}Z"
#: Each writer's own name for its copy, ``<stem>``, ``<suffix>`` and ``<name>`` being the database file's.
SHAPES: dict[str, str] = {
    PRE_ENCRYPT: rf"pre-encrypt-{_S}-<name>",
    DAMAGED: rf"<stem>\.damaged-{_S}(?:-[0-9]+)?<suffix>",
    PRE_REBUILD: rf"<stem>\.pre-rebuild-{_S}(?:-[0-9]+)?<suffix>",
    REPAIR_WORK: rf"<stem>\.salvage-{_S}<suffix>(?:\.partial)?",
    REBUILD_WORK: rf"<stem>\.rebuild-{_S}<suffix>(?:\.partial)?",
    REPLACED: rf"<name>\.replaced-{_S}",
    EXPORT: rf"<name>\.enc-{_S}",
}
_PRE_RESTORE = re.compile(own_net.COPY_NAME)
#: What encrypting a copy in place (:func:`encrypt`) leaves when it is stopped: the encrypted file it was making, or the unencrypted one.
_COPY_STEP = re.compile(rf"(?P<copy>.+)\.(?P<step>enc|replaced)-{_S}")
#: The app's own working folders, each holding copies while a snapshot, a backup or a restore runs; a stop leaves one behind.
FOLDERS: tuple[str, ...] = (".oo-snapshot-", ".oo-backup-", ".restore-", ".merge-probe-", ".bak-build-")
#: A working folder's WHOLE name. Beside a database that lies elsewhere (a link leads there) the app makes only the snapshot's and
#: the plain database download's, each with the eight characters ``tempfile`` gives: that folder is the person's own, and any other name in it may be theirs.
_WORK_NAME = re.compile(r"(?:\.oo-snapshot-|\.oo-backup-|\.restore-|\.merge-probe-|\.bak-build-)[A-Za-z0-9_-]{1,64}")
_BESIDE_NAME = re.compile(r"\.oo-(?:snapshot|backup)-[a-z0-9_]{8}")
#: The one a backup makes in its own destination too, for what is too large for the data folder's drive.
DEST_FOLDERS: tuple[str, ...] = (".bak-build-",)
#: Kinds erased only when the database they are a copy of opens with the passphrase and passes its check.
_NEEDS_ITS_STORE = frozenset({PRE_ENCRYPT, DAMAGED, PRE_REBUILD, REPLACED, REPAIR_WORK, REBUILD_WORK, COPY_WORK})
#: Kinds that are a whole copy of a database, which the person can have encrypted where it is instead of erased. Never a damaged
#: one: it can hold rows SQLite no longer reaches, which an encrypted copy would not have and no comparison would show.
_WHOLE_COPIES = frozenset({PRE_ENCRYPT, PRE_RESTORE, PRE_REBUILD})
_SIDES = ("-wal", "-shm", "-journal")
#: A working file or folder changed more recently than this may still be written to, by this process or another.
RECENT_S = 600.0

# --- the words, fixed, keyed in every locale --------------------------------------------------------------------------------
KEEP_ANCHORS = "The app uses this file, so it is not offered for erasing. Keep it."
KEEP_KEY = "The app signs with this file, so it is not offered for erasing. Keep it."
KEY_UNFINISHED = "The app was stopped while it was writing this key file. It is not offered for erasing yet."
STORE_NOT_OPEN = "The database this is a copy of does not open with your passphrase right now, so this may be the only good copy. It is kept."
STORE_NOT_WHOLE = "The database this is a copy of did not pass its check, so this may be the only good copy. It is kept."
COMPLETE_COPY = "An encryption that stopped may have left this as the only complete copy, so it is not offered for erasing. It is kept."
OTHER_NAME = "This file has another name on the disk (a hard link), so erasing it here would not remove what it holds. Delete the other name first."
REPAIR_UNFINISHED = "A repair that needs this file has not finished, so it is kept until it has."
RECENT = "This changed in the last few minutes, so the app may still be writing it. Try again later."
IN_USE = "The app is using this right now."
NOT_RECORDED = "The app has no record of making this copy, so it does not offer to erase it."
BY_HAND = "On this system the app cannot safely erase a folder in a backup location. If you do not need it, delete it by hand."
ELSEWHERE = "Its Delete button is in Settings, Storage, with the library's earlier copies."
BUSY = "Nothing can be erased while an import, restore, backup, encryption, repair, rebuild or erase is running."
NOT_THE_FILE = "This is not the file that was listed, so nothing was changed. Open the list again."
OVERWRITTEN = "Overwritten, then deleted."
PARTLY = "Partly overwritten, then deleted: the overwrite stopped before the end, so parts of it may remain recoverable on the disk."
NOT_OVERWRITTEN = "It could not be overwritten, so it was not deleted. Nothing was changed."
OVERWRITTEN_KEPT = "It was overwritten, but it could not be deleted afterwards."
PARTLY_KEPT = "It was partly overwritten, and it could not be deleted afterwards, so parts of it may still be readable."
FOLDER_LEFT = "Some of its files could not be overwritten and deleted, so they are still there."
ENCRYPTED_WHOLE = "Encrypted. The unencrypted version was overwritten, then deleted."
ENCRYPTED_NOT_OVERWRITTEN = "Encrypted. The unencrypted version was deleted, but it was not fully overwritten first, so parts of it may remain recoverable on the disk."
UNENCRYPTED_LEFT = (
    "This is not finished: the unencrypted version may still be there, under a second name that the list then shows. "
    "If the list also still shows the file under its own name, the unencrypted one may be the only good copy: keep it."
)
NO_SECOND_NAME = "This drive cannot give a file a second name, which the app needs to undo a failure. The file was not encrypted, and nothing was changed."
NOT_ENCRYPTED = "It could not be encrypted, so it stays as it was."
NO_ROOM = "There is not enough free space on that drive to encrypt this file. Nothing was changed."
BUSY_TO_ENCRYPT = "Nothing can be encrypted while an import, restore, backup, encryption, repair, rebuild or erase is running."
LIMIT = "On an SSD or a copy-on-write file system (APFS, btrfs, ZFS), the drive may still keep old copies of its blocks."

_OLD_LIBRARY = "open_omniscience.db"
_ID_KEY = secrets.token_bytes(32)  # process-local: an identity is an HMAC under it, never a device or file number
_LOCK = threading.Lock()


@dataclass(frozen=True)
class _Found:
    place: str  # "data", "library", "keys", "parts" or "backup-<n>": what the page and the erase name a folder by, never its path
    folder: Path
    name: str
    kind: str
    store: str | None = None  # the database it is a copy of
    is_folder: bool = False


def _identity(place: str, name: str, st: os.stat_result) -> str:
    # a file by its time too; a working folder's own time moves as its files go, and it is erased whole
    text = f"{place}\0{name}\0{st.st_dev}\0{st.st_ino}" + ("" if stat.S_ISDIR(st.st_mode) else f"\0{st.st_size}\0{st.st_mtime_ns}")
    return hmac.new(_ID_KEY, text.encode("utf-8", "surrogateescape"), hashlib.sha256).hexdigest()[:32]


def _names(folder: Path, missed: list[str] | None = None) -> list[str]:
    """The names in ``folder``; ``missed`` is told of a folder that is there and could not be read, or is reached through a link."""
    try:
        if missed is not None and os.path.lexists(folder) and (folder.is_symlink() or os.path.isjunction(folder)):
            missed.append(folder.name)
            return []
        return sorted(e.name for e in os.scandir(folder))
    except FileNotFoundError:
        return []
    except OSError:
        if missed is not None:
            missed.append(folder.name)
        return []


def _data_names(folder: Path, missed: list[str] | None) -> list[str]:
    """:func:`_names` of a folder that may itself be reached through a link (the data folder, a database's, a backup's)."""
    return _names(Path(os.path.realpath(folder)), missed)


def _stores() -> list[tuple[str, Path]]:
    from src.database import at_rest_state

    return at_rest_state.stores()


def _places() -> list[tuple[str, Path]]:
    """``(place, folder)``: the data folder, the folder each database really lies in where that is elsewhere, and every backup folder the
    app remembers having written to that is there now. Each folder once, by its real path."""
    from src.paths import data_dir

    out: list[tuple[str, Path]] = [("data", data_dir())]
    seen = {os.path.realpath(data_dir())}
    n = 0
    for _sid, path in _stores():
        for at in places(path):
            real = os.path.realpath(at.parent)
            if real not in seen:
                seen.add(real)
                n += 1
                out.append((f"library-{n}", at.parent))
    return out


def _destinations(missed: list[str] | None = None) -> list[tuple[str, Path]]:
    import json

    from src.backup.stream_backup import _DESTS_FILE
    from src.paths import data_dir

    if not os.path.lexists(data_dir() / _DESTS_FILE):
        return []
    raw = None
    with contextlib.suppress(OSError):
        folder = own_net.Folder(Path(os.path.realpath(data_dir())))
        try:
            raw = folder.read_small(_DESTS_FILE, 1024 * 1024)
        finally:
            folder.close()
    try:
        known = [str(x) for x in json.loads(raw or b"")]
    except (ValueError, TypeError):
        if missed is not None:
            missed.append(_DESTS_FILE)  # which folders the app remembers is then not known: never read as "none"
        return []
    return [(f"backup-{n}", Path(d)) for n, d in enumerate(known, 1)]


def _for(shape: str, p: Path) -> str:
    return shape.replace("<name>", re.escape(p.name)).replace("<stem>", re.escape(p.stem)).replace("<suffix>", re.escape(p.suffix))


def _shaped(name: str, at: list[tuple[str, Path]]) -> tuple[str, str] | None:
    """``(kind, store id)`` when ``name`` is one of the app's own names for a copy of a database in this folder."""
    for sid, p in at:
        for kind, shape in SHAPES.items():
            if re.fullmatch(_for(shape, p), name):
                return kind, sid
    step = _COPY_STEP.fullmatch(name)
    if step is not None:
        of = _shaped(step["copy"], at) or (("", "corpus") if _PRE_RESTORE.match(step["copy"]) else None)
        if of is not None:
            return (REPLACED if step["step"] == "replaced" else COPY_WORK), of[1]
    return None


def _orphan_log(name: str, at: list[tuple[str, Path]], names: list[str]) -> tuple[str, str] | None:
    """The same for a copy's log whose copy is gone (a stopped erase, a removal by hand): it holds pages of it."""
    for side in _SIDES:
        whole = name.removesuffix(side)
        if whole != name and whole not in names:
            got = _shaped(whole, at)
            return got if got is not None and got[0] in _NEEDS_ITS_STORE else None
    return None


def _work_folder(place: str, folder: Path, name: str, missed: list[str] | None) -> Iterator[_Found]:
    """A working folder by its whole name. One that only begins like the app's is not its own, and is counted: its name could be one no
    answer can carry, or words written to be read in the question."""
    if _WORK_NAME.fullmatch(name):
        yield _Found(place, folder, name, WORK_FOLDER, is_folder=True)
    elif missed is not None:
        missed.append(WORK_FOLDER)


def _all(missed: list[str] | None = None) -> Iterator[_Found]:
    """Every file and folder of the app's own shapes, whatever it holds. ``missed`` gets one entry for each place that is there and
    could not be looked in, so it is never counted as empty."""
    from src.database import segment_open
    from src.paths import data_dir
    from src.safety.data_scope import APP_KEY_NAMES, KEYS_PENDING, KEYS_PENDING_RE

    stores = [(sid, at) for sid, path in _stores() for at in places(path)]
    for place, folder in _places():
        here = os.path.realpath(folder)
        beside = [(sid, at) for sid, at in stores if os.path.realpath(at.parent) == here]
        live = {at.name for _sid, at in beside}
        if place == "data" and _OLD_LIBRARY not in live:
            # Row 1642: copies of a library that was here before DATABASE_URL moved it. Listed with no store of their own, so never
            # offered for erasing: nothing tells whether another good copy exists. The library file itself: at_rest_state.old_library.
            beside.append(("", folder / _OLD_LIBRARY))
        names = _data_names(folder, missed)
        for name in names:
            if name in live:
                continue
            got = _shaped(name, beside) or _orphan_log(name, beside, names)
            if got is not None:
                yield _Found(place, folder, name, got[0], got[1])
            elif place == "data" and _PRE_RESTORE.match(name):
                yield _Found(place, folder, name, PRE_RESTORE, "corpus")
            elif name.startswith(FOLDERS) if place == "data" else _BESIDE_NAME.fullmatch(name):
                yield from _work_folder(place, folder, name, missed)
    base = data_dir()
    for place, folder in _destinations(missed):
        if os.path.realpath(folder) == os.path.realpath(base):
            continue  # looked in above, as "data"
        for name in _data_names(folder, missed):
            if name.startswith(DEST_FOLDERS):
                yield from _work_folder(place, folder, name, missed)
    if os.path.lexists(base / "anchors.db"):
        yield _Found("data", base, "anchors.db", ANCHORS)
    keys = base / "keys"
    inside = _names(keys, missed)
    for name in inside:
        if name in APP_KEY_NAMES and name.endswith((".pem", ".key")):
            yield _Found("keys", keys, name, KEY)
    for name in _names(keys / KEYS_PENDING, missed) if KEYS_PENDING in inside else []:
        if re.fullmatch(KEYS_PENDING_RE, name):
            yield _Found("keys-pending", keys / KEYS_PENDING, name, KEY)
    parts = base / "corpus"
    for name in _names(parts, missed):
        if segment_open.RETIRED_RE.match(name):
            yield _Found("parts", parts, name, OLD_PART)


# --- what a file holds, read from the file ----------------------------------------------------------------------------------
#: A plaintext ML-DSA-65 key file is its public (1952) and secret (4032) keys as they are (FIPS 204); a wrapped one is longer.
_MLDSA_PLAIN_LEN = 1952 + 4032
#: An encrypted Ed25519 key file has no marker, only its length: salt, nonce, the 32 key bytes, tag (``signing._wrap``).
_ED25519_WRAPPED_LEN = 16 + 12 + 32 + 16


def _key_state(folder: own_net.Folder, name: str) -> str:
    """A signing key's state, by its form; no part of a key is ever returned or logged."""
    try:
        fd = folder.open_ro(name)
    except OSError:
        return UNKNOWN
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return UNKNOWN
        raw = os.read(fd, 16 * 1024)
    except OSError:
        return UNKNOWN
    finally:
        os.close(fd)
    if b"BEGIN PRIVATE KEY" in raw or (".key" in name and len(raw) == _MLDSA_PLAIN_LEN):
        return PLAINTEXT
    if ".pem" in name and b"-----BEGIN" not in raw and len(raw) == _ED25519_WRAPPED_LEN:
        return ENCRYPTED
    return ENCRYPTED if b"BEGIN ENCRYPTED PRIVATE KEY" in raw or ".key" in name and len(raw) > _MLDSA_PLAIN_LEN else UNKNOWN


def _db_state(folder: own_net.Folder, name: str, key: str | None) -> str:
    from src.database import at_rest_state

    try:
        with folder.reader(name) as fd:
            st = os.fstat(fd)
            plain = own_net.header_kind(fd) if stat.S_ISREG(st.st_mode) else None
    except OSError:
        return UNKNOWN
    mark = own_net.overwritten_before(name, st)
    if mark is not None:  # this app began to overwrite it: its first bytes are random now and say nothing
        return PLAINTEXT if mark.get("plain") else UNKNOWN
    if plain:
        return PLAINTEXT
    if plain is None or key is None or not at_rest_state._PROBE_LOCK.acquire(timeout=at_rest_state.PROBE_WAIT_S):
        return UNKNOWN
    try:
        return ENCRYPTED if at_rest_state._probe(folder.path / name, key).get("state") == "encrypted" else UNKNOWN
    finally:
        at_rest_state._PROBE_LOCK.release()


def _walk(folder: own_net.Folder, depth: int = 0) -> Iterator[tuple[own_net.Folder, str, os.stat_result]]:
    """Every entry under the HELD ``folder``, the content of a folder before the folder itself, each with the held folder it lies in.
    Each inner folder is entered through its parent's handle and proven to be the one just looked at: a link, a junction, another
    drive, or a folder swapped meanwhile is never entered."""
    here = os.fstat(folder.dfd) if folder.dfd is not None else os.lstat(folder.path)
    for name in sorted(folder.listdir(), key=lambda n: n == ".owner.json"):  # the app's note last: a stopped erase is offered again
        try:
            st = folder.lstat(name)
        except OSError:
            continue
        if stat.S_ISDIR(st.st_mode) and st.st_dev == here.st_dev and depth < 32:
            inner = None
            with contextlib.suppress(OSError):
                inner = folder.enter(name, (st.st_dev, st.st_ino))
            if inner is not None:
                try:
                    yield from _walk(inner, depth + 1)
                finally:
                    inner.close()
        yield folder, name, st


def _folder_facts(root: own_net.Folder, st: os.stat_result) -> tuple[int, float, str]:
    """``(bytes, newest change, state)`` of a held working folder: unencrypted as soon as one file in it has SQLite's plain header."""
    from src.database.connect import room_for_a_reader

    size, newest, plain = 0, st.st_mtime, False
    for folder, name, sub in _walk(root):
        newest = max(newest, sub.st_mtime)
        if not stat.S_ISREG(sub.st_mode):
            continue
        size += sub.st_size
        if not plain and sub.st_size >= 16:
            try:
                room_for_a_reader()
                with folder.reader(name) as fd:
                    plain = stat.S_ISREG(os.fstat(fd).st_mode) and own_net.header_kind(fd) is True
            except OSError:
                continue
    return size, newest, PLAINTEXT if plain else UNKNOWN


# --- what may be erased, and why not ----------------------------------------------------------------------------------------
def _store_opens(sid: str | None, rows: dict[str, dict[str, Any]]) -> bool:
    """Said "encrypted" by the at-rest status (R821: a key opened it, or this installation's record names it) while a key is held. What
    lets a copy of it go is :func:`_store_is_whole`, asked again just before."""
    from src.database.connect import get_passphrase

    return get_passphrase() is not None and (rows.get(sid or "") or {}).get("state") == ENCRYPTED


def _copy_name(name: str) -> str:
    """The copy a log left alone belongs to (:func:`_orphan_log`), or the name itself: the notes name the copy."""
    for side in _SIDES:
        name = name.removesuffix(side)
    return name


def _repair_needs(f: _Found) -> bool:
    """Whether a repair's own note beside the database still names this file (the repair stopped before its end)."""
    if f.kind not in (DAMAGED, REPAIR_WORK):
        return False
    of = _copy_name(f.name)
    try:
        folder = own_net.Folder(Path(os.path.realpath(f.folder)))
    except OSError:
        return True
    try:
        for name in folder.listdir():
            if ".salvage-" in name and name.endswith(".json"):
                raw = folder.read_small(name, 4 * 1024 * 1024)
                if raw is None or name == of + ".json" or of.encode("utf-8", "surrogateescape") in raw:
                    return True  # one that could not be read may name this one
    except OSError:
        return True
    finally:
        folder.close()
    return False


def _folder_kept(f: _Found, root: own_net.Folder, st: os.stat_result) -> str | None:
    """Why the held working folder is not offered: another user's, or in use by this process or another (its owner's note, the lock a
    copy holds on it while it is read)."""
    from src.backup.stream_backup import _OWNER_MARKER, _owner_state, is_active_staging
    from src.database import connect
    from src.database.at_rest_state import _SEGMENT_NAME
    from src.safety.data_scope import APP_KEY_NAMES, KEYS_PENDING

    getuid = getattr(os, "getuid", None)
    if getuid is not None and st.st_uid != getuid():
        return NOT_RECORDED
    if any(n in APP_KEY_NAMES or n in (KEYS_PENDING, "anchors.db") for n in root.listdir()):
        return NOT_RECORDED  # the app's keys folder or data folder under another name
    if not f.name.startswith(".oo-snapshot-") and any(_SEGMENT_NAME.match(n) for n in root.listdir()):
        return NOT_RECORDED  # the library's parts folder under another name; only a snapshot's copy keeps a part's own name
    noted = root.read_small(_OWNER_MARKER, 64 * 1024) is not None
    if f.place != "data" and f.name.startswith(".oo-backup-") and not noted:
        return NOT_RECORDED  # the download writes the note first; without it the folder may be the person's
    if f.place.startswith("backup-") and (root.dfd is None or not noted):
        # Others may write in a backup folder. Without the app's own note inside, a folder there may be the person's, renamed by
        # someone; and on Windows, where a folder is not held while it is walked, one could be swapped for another meanwhile.
        return NOT_RECORDED if root.dfd is not None else BY_HAND
    path = f.folder / f.name
    if is_active_staging(path) or os.path.realpath(path) in connect._active_work or connect._folder_in_use(root.dfd) or _owner_state(path) == "alive":
        return IN_USE
    return None


def _why_kept(f: _Found, rows: dict[str, dict[str, Any]], newest: float) -> str | None:
    """Why this one is not offered for erasing now, or None. A restore's safety copy and an encryption's unfinished copy keep the
    rules of their own modules, asked by the caller."""
    if f.kind == ANCHORS:
        return KEEP_ANCHORS
    if f.kind == KEY:
        return KEEP_KEY if f.place == "keys" else KEY_UNFINISHED
    if f.kind == OLD_PART:
        return ELSEWHERE
    if f.kind == PRE_ENCRYPT and own_net.may_be_the_complete_copy(_copy_name(f.name)):
        return COMPLETE_COPY
    if f.kind in _NEEDS_ITS_STORE and not _store_opens(f.store, rows):
        return STORE_NOT_OPEN
    if _repair_needs(f):
        return REPAIR_UNFINISHED
    if f.kind in (WORK_FOLDER, REPAIR_WORK, REBUILD_WORK, REPLACED, COPY_WORK) and time.time() - newest < RECENT_S:
        return RECENT
    return None


def _store_rows() -> dict[str, dict[str, Any]]:
    from src.database import at_rest_state

    return {r["store"]: r for r in at_rest_state.status().get("stores") or []}


class _NotLookedAt(Exception):
    """A name of the app's own shape that is a link, or not what it should be: counted, never silently left out."""


def _row(f: _Found, rows: dict[str, dict[str, Any]], key: str | None, safety: dict[str, dict], exports: dict[str, dict]) -> dict[str, Any] | None:
    """One line of the list, or None when the file is encrypted under the held passphrase. Raises :class:`_NotLookedAt`."""
    folder = own_net.Folder(Path(os.path.realpath(f.folder)))
    why = None
    try:
        st = folder.lstat(f.name)
        if (stat.S_ISDIR(st.st_mode) if f.is_folder else stat.S_ISREG(st.st_mode)) is False:
            raise _NotLookedAt
        if f.is_folder:
            root = folder.enter(f.name, (st.st_dev, st.st_ino))
            try:
                size, newest, state = _folder_facts(root, st)
                why = _folder_kept(f, root, st)
            finally:
                root.close()
        else:
            size, newest = st.st_size, st.st_mtime
            for side in _SIDES:
                with contextlib.suppress(OSError):
                    size += folder.lstat(f.name + side).st_size
            state = _key_state(folder, f.name) if f.kind == KEY else _db_state(folder, f.name, key)
    finally:
        folder.close()
    if state == ENCRYPTED:
        return None
    why = why or _why_kept(f, rows, newest)
    if f.kind == PRE_RESTORE:
        got = safety.get(f.name)
        why = NOT_RECORDED if got is None else (str(got.get("reason")) if not got.get("deletable") else None)
    elif f.kind == EXPORT:
        why = None if f.store and f.name in exports else NOT_RECORDED  # with no store (row 1642) the name may be another file's
    if why is None and not f.is_folder and st.st_nlink > 1:
        why = OTHER_NAME
    return {
        "place": f.place, "name": f.name, "kind": f.kind, "store": f.store, "bytes": size, "state": state,
        "changed_at": datetime.fromtimestamp(newest, UTC).isoformat(timespec="seconds"),
        "id": _identity(f.place, f.name, st), "erase": why is None, "why": why,
        "encrypt": state == PLAINTEXT and _can_encrypt(f, st, rows, safety),
        "checks_store": f.kind in _NEEDS_ITS_STORE,  # its database is checked first, which can take minutes: the question says so
    }


def _can_encrypt(f: _Found, st: os.stat_result, rows: dict[str, dict[str, Any]], safety: dict[str, dict]) -> bool:
    """Whether this copy can be encrypted where it is (:func:`encrypt`): a whole copy, alone (no log, no second name), which this app
    did not begin to overwrite, while the library opens with the held passphrase; a safety copy only when the record names it and no
    whole-library check is still owed (until it is done, that copy is the state to go back to)."""
    if f.kind == PRE_RESTORE:
        from src.backup.merge import unverified_activation

        if f.name not in safety or unverified_activation() is not None:
            return False
    return (
        f.kind in _WHOLE_COPIES and _store_opens("corpus", rows) and _copy_name(f.name) == f.name and st.st_nlink == 1
        and own_net.overwritten_before(f.name, st) is None
        and not any(os.path.lexists(f.folder / (f.name + side)) for side in _SIDES)
    )


def find() -> dict[str, Any]:
    """The list: ``{"files": [...], "unread": n, "kept": {"n", "bytes"}}``. ``unread`` counts the files and folders that could not
    be looked at; ``kept``, the pre-restore copies that stay until a later import or restore has been checked. File names
    only, never a folder's path. Empty for a library that is not encrypted: there every file is as readable as these. Read only:
    nothing is made, changed or removed. Never raises."""
    from src.database import enc_leftover
    from src.database.connect import get_passphrase

    out: dict[str, Any] = {"files": [], "unread": 0, "kept": {"n": 0, "bytes": 0}}
    try:
        rows, key = _store_rows(), get_passphrase()
        if (rows.get("corpus") or {}).get("state") == "plaintext":
            return out
        copies = own_net.list_copies()
        safety = {c["name"]: c for c in copies.get("copies") or []}
        out["kept"] = copies.get("kept")  # encrypted ones too: what the wait for a checked import costs in room
        exports = {c["name"]: c for c in enc_leftover.list_leftovers()}
        missed: list[str] = []
        found = list(_all(missed))
        out["unread"] = len(missed)
    except Exception as exc:  # noqa: BLE001 - said as "could not be looked at", never as an empty list
        log_failure(_LOG, "the unencrypted copies could not be looked for", exc)
        return {"files": [], "unread": None}
    for f in found:
        try:
            row = _row(f, rows, key, safety, exports)
        except FileNotFoundError:
            continue
        except Exception as exc:  # noqa: BLE001 - one that cannot be looked at is counted, and the others are still listed
            log_failure(_LOG, "a copy could not be looked at", exc)
            out["unread"] += 1
            continue
        if row is not None:
            out["files"].append(row)
    return out


# --- erasing one ------------------------------------------------------------------------------------------------------------
def _store_is_whole(sid: str, key: str) -> bool:
    """Whether the database ``sid`` opens with ``key`` now and passes SQLite's quick check. It can take minutes on a large one."""
    from src.database.connect import connect

    path = dict(_stores()).get(sid)
    if path is None:
        return False
    try:
        conn = connect(path, key=key, check_same_thread=False, read_only=True)
    except Exception:  # noqa: BLE001 - it does not open: the copy stays
        return False
    try:
        return bool(conn.execute("PRAGMA cipher_version").fetchone()) and conn.execute("PRAGMA quick_check").fetchone()[0] == "ok"
    except Exception:  # noqa: BLE001 - as above
        return False
    finally:
        conn.close()


def _in_use_idents() -> set[tuple[int, int]] | None:
    """The identity of every file the app itself uses: its databases with their logs, the anchor book, the library's parts and all
    that lies in the keys folder. Whatever the names said, none of them is ever overwritten here. None when one could not be read."""
    from src.paths import data_dir

    base = Path(os.path.realpath(data_dir()))
    files = [Path(str(at) + side) for _sid, p in _stores() for at in places(p) for side in ("", *_SIDES)]
    missed: list[str] = []
    for folder in (base / "corpus", base / "keys", base / "keys" / ".pending"):
        files += [folder / n for n in _data_names(folder, missed)]
    out: set[tuple[int, int]] = set()
    for f in files:
        try:
            st = os.stat(f)
        except FileNotFoundError:
            continue
        except OSError:
            return None
        out.add((st.st_dev, st.st_ino))
    return None if missed else out


def _erase_file(folder: own_net.Folder, name: str, want: tuple[int, int], used: set[tuple[int, int]], *, record: bool = True) -> str:
    """Overwrite and remove ONE ordinary file, held by a descriptor, never one of ``used``. ``whole``, ``partial``, or the sentence that
    says what is left."""
    if want in used:
        return NOT_THE_FILE  # before it is opened: closing it again would drop this process's locks on it (row 1721)
    try:
        fd = folder.open_to_erase(name)
    except OSError:
        return NOT_THE_FILE
    fd_open = True
    try:
        held = os.fstat(fd)
        if (held.st_dev, held.st_ino) != want or not stat.S_ISREG(held.st_mode) or held.st_nlink != 1 or want in used:
            return NOT_THE_FILE
        prior = own_net.overwritten_before(name, held) if record else None
        plain = prior.get("plain") if prior else own_net.header_kind(fd)
        # marked before the first byte is written: a stop inside the overwrite must not leave random bytes that read as "encrypted"
        if record and not own_net.note_overwritten(name, held, "pending", plain):
            return NOT_OVERWRITTEN
        done = own_net.overwrite_before_delete(folder, name, held)
        if done not in ("whole", "partial"):
            if record:
                own_net._undo_pending(name, held, prior, plain)
            return NOT_OVERWRITTEN if done == own_net.NOT_OVERWRITTEN else NOT_THE_FILE
        if record:
            own_net.note_overwritten(name, held, done, plain)
        try:
            last = folder.lstat(name)
            if (last.st_dev, last.st_ino) != want:
                return OVERWRITTEN_KEPT if done == "whole" else PARTLY_KEPT
            if os.name != "posix":
                os.close(fd)  # Windows refuses to delete a file this process holds open
                fd_open = False
            folder.unlink(name)
        except OSError:
            return OVERWRITTEN_KEPT if done == "whole" else PARTLY_KEPT
        if record:
            own_net.drop_overwritten(name)
        return done
    finally:
        if fd_open:
            os.close(fd)


def _erase_tree(f: _Found, parent: own_net.Folder, want: tuple[int, int], used: set[tuple[int, int]]) -> str:
    """The same for a working folder, through held folders only (:func:`_walk`): each ordinary file in it is overwritten and removed, a
    link in it is removed and never followed, then the empty folders go. What could not be overwritten stays."""
    try:
        root = parent.enter(f.name, want)
    except OSError:
        return NOT_THE_FILE
    try:
        why = _folder_kept(f, root, parent.lstat(f.name))  # asked again; the lock it takes is held until the end
        if why is not None:
            return why
        partial = left = False
        for folder, name, st in _walk(root):
            got = _erase_entry(folder, name, st, used)
            partial, left = partial or got == "partial", left or got not in ("whole", "partial")
    finally:
        root.close()
    try:
        parent.rmdir(f.name)
    except OSError:
        left = True
    return FOLDER_LEFT if left else ("partial" if partial else "whole")


def _erase_entry(folder: own_net.Folder, name: str, st: os.stat_result, used: set[tuple[int, int]]) -> str:
    try:
        if stat.S_ISREG(st.st_mode):
            return _erase_file(folder, name, (st.st_dev, st.st_ino), used, record=False)
        if stat.S_ISDIR(st.st_mode):
            folder.rmdir(name)  # only when empty; a junction's own entry goes, never what it leads to
        else:
            folder.unlink(name)
        return "whole"
    except OSError:
        return FOLDER_LEFT


def _busy_here(busy: Callable[[], list[str]]) -> bool:
    from src.database.encrypt_tool import export_running
    from src.database.rebuild import REBUILD_JOB
    from src.database.repair import REPAIR_JOB

    try:
        return bool(busy()) or export_running() or any(j.status().get("state") == "running" for j in (REBUILD_JOB, REPAIR_JOB))
    except Exception:  # noqa: BLE001 - what cannot say is running
        return True


def erase(place: str, name: str, ident: str, busy: Callable[[], list[str]]) -> dict[str, Any]:
    """Erase the ONE file or folder the person chose, by the place, name and identity the list gave it. ``{"removed", "name",
    "message", "note"?, "overwritten"?}``. Never raises."""
    with _LOCK:
        try:
            return _erase(place, name, ident, busy)
        except Exception as exc:  # noqa: BLE001 - said as not done; what happened is in the log, without a path
            log_failure(_LOG, "an unencrypted copy could not be erased", exc)
            return {"removed": False, "name": None, "message": NOT_THE_FILE}


def _erase(place: str, name: str, ident: str, busy: Callable[[], list[str]]) -> dict[str, Any]:
    out: dict[str, Any] = {"removed": False, "name": None}
    f = next((x for x in _all() if x.place == place and x.name == name), None)  # from here the folder listing's own name
    if f is None:
        return {**out, "message": NOT_THE_FILE}
    out["name"] = f.name
    folder = own_net.Folder(Path(os.path.realpath(f.folder)))  # held from here to the end
    try:
        return {**out, **_erase_held(f, folder, ident, busy)}
    finally:
        folder.close()


def _erase_held(f: _Found, folder: own_net.Folder, ident: str, busy: Callable[[], list[str]]) -> dict[str, Any]:
    from src.backup.own_net import remove_copy
    from src.database import at_rest_state, enc_leftover
    from src.database.connect import get_passphrase

    st = folder.lstat(f.name)
    if not hmac.compare_digest(_identity(f.place, f.name, st), str(ident)):
        return {"message": NOT_THE_FILE}
    if _busy_here(busy):
        return {"message": BUSY}
    if f.kind == PRE_RESTORE:
        return remove_copy(f.name, busy=busy)
    if f.kind == EXPORT and not f.store:
        return {"message": NOT_RECORDED}
    if f.kind == EXPORT:
        return enc_leftover.remove_leftover(f.name, busy=busy)
    why = OTHER_NAME if not f.is_folder and st.st_nlink > 1 else _why_kept(f, _store_rows(), _newest(f, folder, st))
    if why is not None:
        return {"message": why}
    if f.kind in _NEEDS_ITS_STORE:
        key = get_passphrase()
        if key is None or not _store_is_whole(str(f.store), key):
            return {"message": STORE_NOT_WHOLE}
        if _busy_here(busy):  # the check can take minutes
            return {"message": BUSY}
        if not hmac.compare_digest(_identity(f.place, f.name, folder.lstat(f.name)), str(ident)):  # changed during it
            return {"message": NOT_THE_FILE}
    used = _in_use_idents()
    if used is None:
        return {"message": NOT_OVERWRITTEN}
    want = (st.st_dev, st.st_ino)
    if f.is_folder:
        done = _erase_tree(f, folder, want, used)
    else:
        done = _erase_with_its_log(folder, f.name, want, used)
        at_rest_state.forget_copy(f.folder / f.name)
    if done in ("whole", "partial"):
        return {"removed": True, "overwritten": done, "message": OVERWRITTEN if done == "whole" else PARTLY, "note": LIMIT}
    return {"message": done}


def _newest(f: _Found, folder: own_net.Folder, st: os.stat_result) -> float:
    if not f.is_folder:
        return st.st_mtime
    root = folder.enter(f.name, (st.st_dev, st.st_ino))
    try:
        return _folder_facts(root, st)[1]
    finally:
        root.close()


def _erase_with_its_log(folder: own_net.Folder, name: str, want: tuple[int, int], used: set[tuple[int, int]]) -> str:
    """The copy and its log files. The logs go first, so while one is left the copy stays, and so does its line in the list; but only
    once the copy itself is known to be writable and marked, so its own refusal never costs it its log."""
    if not any(_there(folder, name + side) for side in _SIDES):
        return _erase_file(folder, name, want, used)
    try:
        if want in used or folder.lstat(name).st_nlink != 1:  # before it is opened, as in _erase_file
            return NOT_THE_FILE
        fd = folder.open_rw(name)
    except OSError:
        return NOT_OVERWRITTEN
    try:
        held = os.fstat(fd)
        if (held.st_dev, held.st_ino) != want or not stat.S_ISREG(held.st_mode) or held.st_nlink != 1 or want in used:
            return NOT_THE_FILE
        prior = own_net.overwritten_before(name, held)
        plain = prior.get("plain") if prior else own_net.header_kind(fd)
    finally:
        os.close(fd)
    if not own_net.note_overwritten(name, held, "pending", plain):
        return NOT_OVERWRITTEN
    sides = _erase_sides(folder, name, used)
    if sides not in ("whole", "partial"):
        own_net._undo_pending(name, held, prior, plain)
        return sides
    main = _erase_file(folder, name, want, used)
    if main in (NOT_OVERWRITTEN, NOT_THE_FILE):
        return FOLDER_LEFT  # its log is gone, so "nothing was changed" is no longer true
    return sides if main == "whole" else main


def _there(folder: own_net.Folder, name: str) -> bool:
    try:
        folder.lstat(name)
    except OSError:
        return False
    return True


def _erase_sides(folder: own_net.Folder, name: str, used: set[tuple[int, int]]) -> str:
    """Its log files hold pages of it too."""
    done = "whole"
    for side in _SIDES:
        try:
            st = folder.lstat(name + side)
        except OSError:
            continue
        got = _erase_file(folder, name + side, (st.st_dev, st.st_ino), used, record=False)
        if got not in ("whole", "partial"):
            return FOLDER_LEFT
        done = "partial" if got == "partial" else done
    return done


# --- encrypting one ---------------------------------------------------------------------------------------------------------
def encrypt(place: str, name: str, ident: str, busy: Callable[[], list[str]]) -> dict[str, Any]:
    """Encrypt the ONE copy the person chose, where it is and under its name, with the passphrase the library is open with.
    ``{"encrypted", "name", "message", "note"?}``. When it is refused or fails the copy is as it was. Never raises."""
    with _LOCK:
        try:
            return _encrypt(place, name, ident, busy)
        except Exception as exc:  # noqa: BLE001 - said as not done; what happened is in the log, without a path
            log_failure(_LOG, "an unencrypted copy could not be encrypted", exc)
            return {"encrypted": False, "name": None, "message": NOT_ENCRYPTED}


def _encrypt(place: str, name: str, ident: str, busy: Callable[[], list[str]]) -> dict[str, Any]:
    from src.database import at_rest_state
    from src.database.connect import get_passphrase
    from src.database.encrypt_tool import CopyCannotBeUndone, EncryptNoRoom, encrypt_copy

    out: dict[str, Any] = {"encrypted": False, "name": None}
    f = next((x for x in _all() if x.place == place and x.name == name and x.kind in _WHOLE_COPIES), None)
    if f is None:
        return {**out, "message": NOT_THE_FILE}
    out["name"] = f.name
    at = Path(os.path.realpath(f.folder)) / f.name
    st = os.lstat(at)
    if not stat.S_ISREG(st.st_mode) or not hmac.compare_digest(_identity(f.place, f.name, st), str(ident)):
        return {**out, "message": NOT_THE_FILE}
    if _busy_here(busy):
        return {**out, "message": BUSY_TO_ENCRYPT}
    key, used, want = get_passphrase(), _in_use_idents(), (st.st_dev, st.st_ino)
    safety = {c["name"]: c for c in own_net.list_copies().get("copies") or []}
    if key is None or used is None or want in used or not _can_encrypt(f, st, _store_rows(), safety):
        return {**out, "message": NOT_ENCRYPTED}
    try:
        done = own_net.encrypt_copy(f.name, want, key) if f.kind == PRE_RESTORE else encrypt_copy(at, key, want)
    except EncryptNoRoom:
        return {**out, "message": NO_ROOM}
    except CopyCannotBeUndone:
        return {**out, "message": NO_SECOND_NAME}
    at_rest_state.forget_copy(f.folder / f.name)
    if done == "left":
        return {**out, "message": UNENCRYPTED_LEFT}
    return {**out, "encrypted": True, "message": ENCRYPTED_WHOLE if done == "whole" else ENCRYPTED_NOT_OVERWRITTEN, "note": LIMIT}
